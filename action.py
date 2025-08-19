import os
import sys
import time
import dataclasses
import base64
import uuid
import json
import urllib.request

from werkzeug.middleware.proxy_fix import ProxyFix
import google.oauth2.credentials
from google_auth_oauthlib.flow import Flow 
from googleapiclient.discovery import build
from flask import Flask, request, jsonify, send_from_directory, session, redirect, url_for
import looker_sdk 
import google.auth
from vertexai.generative_models import GenerativeModel, Part
from looker_action_api_models import ActionHubResponse, Integration, FormField
import vertexai

app = Flask(__name__)

# When running on App Engine, the app is behind a load balancer that
# terminates TLS. Werkzeug/Flask needs to be told to trust the X-Forwarded-*
# headers sent by the proxy in order to correctly generate external URLs with https.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# Helper to convert dataclasses to dicts, filtering out None values for clean JSON.
def _dataclass_to_dict(obj):
    """
    Recursively converts a dataclass instance to a dictionary,
    omitting keys where the value is None.
    """
    def dict_factory(data):
        return {k: v for (k, v) in data if v is not None}
    return dataclasses.asdict(obj, dict_factory=dict_factory)

# A secret key is required for Flask session management.
# For App Engine, it's best practice to set this as an environment variable
# in your app.yaml file.
app.secret_key = os.environ.get('FLASK_SECRET_KEY', 'a-fallback-secret-key-for-local-dev')

# Configure session cookie for cross-site requests (from Google back to the app).
# This is crucial for the OAuth 2.0 redirect flow to work correctly, as modern
# browsers default to SameSite=Lax, which prevents cookies from being sent
# on cross-site requests after the redirect from Google.
app.config.update(
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_SAMESITE='None'
)

# Global flag to track Vertex AI initialization
_vertex_ai_initialized = False

# Initialize Vertex AI client once at startup for efficiency
try:
    gcp_project_id = os.environ.get("GCP_PROJECT_ID")
    gcp_location = os.environ.get("GCP_LOCATION")
    if gcp_project_id and gcp_location:
        vertexai.init(project=gcp_project_id, location=gcp_location)
        _vertex_ai_initialized = True
        print("--- Vertex AI initialized successfully. ---")
    else:
        print("--- Vertex AI not initialized: GCP_PROJECT_ID or GCP_LOCATION missing. ---", file=sys.stderr)
except Exception as e:
    print(f"--- Could not initialize Vertex AI: {e} ---", file=sys.stderr)

# IMPORTANT: You must create OAuth 2.0 Client ID credentials and download the JSON file.
# The file should be named 'client_secrets.json' and placed in the same directory as this script.
CLIENT_SECRETS_FILE = 'client_secrets.json'
SCOPES = ['https://www.googleapis.com/auth/presentations', 'https://www.googleapis.com/auth/userinfo.email', 'openid', 'https://www.googleapis.com/auth/userinfo.profile']

# --- Action Configuration ---
# This version string is part of the action's unique name.
# Increment this version when making breaking changes to the action's form or
# authentication, as it will require users to re-enable the action in Looker.
ACTION_VERSION = "v38"
# ---

@app.route('/', methods=['GET', 'POST'])
def index():
    """
    Handles both the user-facing login page (GET) and the Looker
    Action Hub discovery request (POST).
    """
    if request.method == 'POST':
        # This is a discovery request from the Looker Action Hub.

        # This defines the action for Looker, now using the built-in stateful
        # OAuth flow for a much smoother user experience.
        integration = Integration(
            name=f"google_slides_ai_{ACTION_VERSION}",
            label=f"Send to Google Slides ({ACTION_VERSION})",
            description="Creates a Google Slides presentation from a dashboard, with an AI-generated summary for each tile.",
            supported_action_types=["dashboard"],
            url=url_for('execute', _external=True),
            # Reverting to a manual, non-stateful OAuth flow
            uses_oauth=False,
            stateful=False,
            form_url=url_for('action_form', _external=True)
        )

        action_hub_response = ActionHubResponse(
            label="Google Slides with AI Summary",
            integrations=[integration]
        )

        response_json = _dataclass_to_dict(action_hub_response)
        print("--- DISCOVERY: Sending action definition to Looker: ---")
        print(json.dumps(response_json, indent=2))
        return jsonify(response_json)

    # For GET requests, show a simple landing page. The primary use of this
    # service is as a Looker Action, not a standalone web app.
    return """
<html>
    <head><title>Looker Google Slides AI Action</title></head>
    <body style="font-family: sans-serif; text-align: center; padding: 20px 50px;">
        {message}
        <h1>Looker Google Slides AI Action</h1>
        <p>This service is a <a href="https://cloud.google.com/looker/docs/reference/action-hub" target="_blank">Looker Action</a>.</p>
        <p>It is intended to be used from within the Looker application's "Send" or "Schedule" dialogs.</p>
    </body>
</html>
"""

@app.route('/form', methods=['POST'])
def action_form():
    """
    Provides the form for the Looker action, which Looker fetches when a user
    selects this action.
    """
    print("--- FORM: Looker requested the action form. ---")
    login_url = url_for('login', _external=True)
    description = (
        "Step 1: <a href=\"{login_url}\" target=\"_blank\">Click here to generate Google credentials</a>. "
        "A new tab will open. After you log in, you will see a block of JSON text. "
        "Step 2: Copy the entire block of text. "
        "Step 3: Paste it into this text box."
    ).format(login_url=login_url)

    form_field = FormField(
        name="google_credentials_json",
        label="Google Credentials (JSON)",
        description=description,
        type="textarea",
        required=True
    )
    
    # Per the docs, the response should be a JSON array of form field objects.
    return jsonify([_dataclass_to_dict(form_field)])

@app.route('/login', methods=['GET'])
def login():
    """
    This endpoint now simply starts the Google OAuth flow for the user.
    """
    return redirect(url_for('authorize', _external=True))

@app.route('/authorize', methods=['GET'])
def authorize():
    """
    Start the OAuth 2.0 authorization flow with Google.
    """
    print("--- AUTHORIZE: Starting Google OAuth flow. ---")
    flow = Flow.from_client_secrets_file(
        CLIENT_SECRETS_FILE,
        scopes=SCOPES,
        redirect_uri=url_for('oauth2callback', _external=True)
    )
    authorization_url, _ = flow.authorization_url(
        access_type='offline',
        include_granted_scopes='true',
        # Force the Google consent screen to appear every time.
        prompt='consent'
    )
    return redirect(authorization_url)

@app.route('/oauth2callback')
def oauth2callback():
    """
    Handle the OAuth 2.0 callback from Google. If this is part of a Looker
    action flow, it displays the credentials as JSON for the user to copy.
    """
    flow = Flow.from_client_secrets_file(
        CLIENT_SECRETS_FILE,
        scopes=SCOPES,
        redirect_uri=url_for('oauth2callback', _external=True)
    )
    flow.fetch_token(authorization_response=request.url)
    
    credentials = flow.credentials
    creds_dict = {
        'token': credentials.token,
        'refresh_token': credentials.refresh_token,
        'token_uri': credentials.token_uri,
        'client_id': credentials.client_id,
        'client_secret': credentials.client_secret,
        'scopes': credentials.scopes
    }

    # Display the credentials to the user to copy/paste back into Looker.
    creds_json_string = json.dumps(creds_dict, indent=2)
    return f"""
<html>
    <head><title>Your Credentials</title></head>
    <body style="font-family: sans-serif; padding: 20px;">
        <h2>Authentication Successful!</h2>
        <p>Copy the text below and paste it into the 'Google Credentials (JSON)' field in the Looker action form.</p>
        <textarea readonly style="width: 100%; height: 250px; font-family: monospace; border: 1px solid #ccc; padding: 10px;">{creds_json_string}</textarea>
        <br><br>
        <button onclick="window.close()">Close this window</button>
    </body>
</html>
"""

def _process_dashboard_elements(sdk: looker_sdk, elements: list) -> list[tuple[str, str, str]]:
    """
    Processes each valid dashboard element by:
    1. Rendering it to a PNG.
    2. Generating an AI summary for the PNG.
    3. Base64 encoding the PNG for embedding and discarding the raw bytes.
    This processes one tile at a time to conserve memory.
    Returns a list of tuples, where each tuple contains:
    (element_title, png_base64_string, summary_text)
    """
    processed_elements = []
    for i, element in enumerate(elements):
        print(f"\n--- Processing element {i+1}/{len(elements)}: '{element.title or element.id}' ---")
        query_id = None

        if element.query and element.query.id:
            print(f"---   Found query via 'element.query.id'")
            query_id = element.query.id
        elif element.look and element.look.query and element.look.query.id:
            print(f"---   Found query via 'element.look.query.id'")
            query_id = element.look.query.id
        elif element.result_maker and element.result_maker.query and element.result_maker.query.id:
            print(f"---   Found query via 'element.result_maker.query.id'")
            query_id = element.result_maker.query.id
        else:
            print(f"---   Could not find a query for element of type '{element.type}'. [element.query: {bool(element.query)}, element.look: {bool(element.look)}, element.result_maker: {bool(element.result_maker)}]")

        if not query_id:
            print(f"---   SKIPPING element. ---")
            continue
        
        try:
            # 1. Render the tile to get PNG bytes
            render_task = sdk.create_query_render_task(query_id=query_id, result_format="png", width=960, height=540)
            if not (render_task and render_task.id):
                print(f"---   Failed to create render task for element {element.id}. Skipping. ---")
                continue

            delay = 0.5
            timeout_seconds = 300.0
            start_time = time.time()
            png_bytes = None
            while time.time() - start_time < timeout_seconds:
                poll = sdk.render_task(render_task.id)
                if poll.status == "success":
                    print(f"---   Successfully rendered tile for element {element.id}. ---")
                    png_bytes = sdk.render_task_results(render_task.id)
                    break
                if poll.status == "failure":
                    print(f"---   Render task failed for element {element.id}. Skipping. ---", file=sys.stderr)
                    break
                time.sleep(delay)
            
            if not png_bytes:
                print(f"---   Could not retrieve rendered PNG for element {element.id}. Skipping. ---", file=sys.stderr)
                continue

            # 2. Generate AI summary for the PNG
            summary_text = _generate_ai_summary(png_bytes)
            if not summary_text.startswith("Error:"):
                print(f"---   Successfully generated summary. ---")

            # 3. Base64 encode and discard raw bytes to save memory
            png_base64 = base64.b64encode(png_bytes).decode('utf-8')
            del png_bytes

            tile_title = element.title or "Untitled Visualization"
            processed_elements.append((tile_title, png_base64, summary_text))

        except Exception as e:
            print(f"---   Error processing element {element.id}: {e}. Skipping. ---", file=sys.stderr)

    return processed_elements

def _generate_ai_summary(png_bytes: bytes) -> str:
    """Generates a text summary for a single visualization image."""
    if not _vertex_ai_initialized:
        print("---   Skipping AI summary: Vertex AI not initialized. ---", file=sys.stderr)
        return "AI summary generation skipped due to initialization error."

    try:
        model = GenerativeModel("gemini-2.5-pro-exp-03-25")
        image_part = Part.from_data(data=png_bytes, mime_type="image/png")
        prompt = "Summarize the key insights from this visualization."
        response = model.generate_content([prompt, image_part])
        return response.text
    except Exception as e:
        error_message = f"Failed to generate summary: {e}"
        print(f"---   {error_message} ---", file=sys.stderr)
        return f"Error: {error_message}"

def _create_slides_presentation(credentials: google.oauth2.credentials.Credentials, dashboard_title: str, processed_elements: list[tuple[str, str, str]], filter_summary: str) -> str:
    """
    Creates a Google Slides presentation from visualizations and summaries.
    Returns the URL of the created presentation.
    """
    print("--- Creating Google Slides presentation ---")
    try:
        slides_service = build('slides', 'v1', credentials=credentials)
        print("--- SLIDES_API: Attempting to create presentation... ---")
        presentation = slides_service.presentations().create(body={'title': f'Looker Report: {dashboard_title}'}).execute()
        presentation_id = presentation.get('presentationId')
        print(f"--- SLIDES_API: Successfully created presentation with ID: {presentation_id} ---")
    except Exception as e:
        # Check if it's a Google API client error to log detailed info
        if hasattr(e, 'content'):
            error_details = json.loads(e.content.decode('utf-8'))
            print(f"--- SLIDES_API: FAILED with HttpError. Status: {e.resp.status}, Reason: {e.resp.reason}", file=sys.stderr)
            print(f"--- SLIDES_API: Error details: {json.dumps(error_details, indent=2)}", file=sys.stderr)
        # Re-raise the exception to be caught by the main execute handler
        raise e

    presentation_details = slides_service.presentations().get(presentationId=presentation_id).execute()
    first_slide_id = presentation_details['slides'][0]['objectId']

    all_requests = [
        {'deleteObject': {'objectId': first_slide_id}}
    ]

    title_slide_id = f"title_slide_{uuid.uuid4()}"
    title_id = f"title_{uuid.uuid4()}"
    subtitle_id = f"subtitle_{uuid.uuid4()}"

    subtitle_text = f"Generated on {time.strftime('%Y-%m-%d')}"
    if filter_summary:
        subtitle_text += f"\n\nFilters Applied:\n{filter_summary}"

    title_slide_requests = [
        {'createSlide': {
            'objectId': title_slide_id,
            'slideLayoutReference': {'predefinedLayout': 'TITLE_SLIDE'},
            'placeholderIdMappings': [
                {'layoutPlaceholder': {'type': 'CENTERED_TITLE'}, 'objectId': title_id},
                {'layoutPlaceholder': {'type': 'SUBTITLE'}, 'objectId': subtitle_id}
            ]
        }},
        {'insertText': {
            'objectId': title_id,
            'text': dashboard_title
        }},
        {'insertText': {
            'objectId': subtitle_id,
            'text': subtitle_text
        }}
    ]
    all_requests.extend(title_slide_requests)

    for i, (element_title, png_base64, summary_text) in enumerate(processed_elements):
        slide_id = f"slide_{i}_{uuid.uuid4()}"
        viz_title_id = f"viz_title_{i}_{uuid.uuid4()}"
        image_id = f"image_{i}_{uuid.uuid4()}"
        textbox_id = f"textbox_{i}_{uuid.uuid4()}"

        slide_requests = [
            {'createSlide': {
                'objectId': slide_id, 
                'slideLayoutReference': {'predefinedLayout': 'TITLE_ONLY'},
                'placeholderIdMappings': [
                    {'layoutPlaceholder': {'type': 'TITLE'}, 'objectId': viz_title_id}
                ]
            }},
            {'insertText': {
                'objectId': viz_title_id,
                'text': element_title
            }},
            {'createImage': {
                'objectId': image_id,
                'url': f'data:image/png;base64,{png_base64}',
                'elementProperties': {
                    'pageObjectId': slide_id,
                    'size': {'height': {'magnitude': 280, 'unit': 'PT'}, 'width': {'magnitude': 480, 'unit': 'PT'}},
                    'transform': {'scaleX': 1, 'scaleY': 1, 'translateX': 210, 'translateY': 80, 'unit': 'PT'}
                }
            }},
            {'createShape': {
                'objectId': textbox_id, 'shapeType': 'TEXT_BOX',
                'elementProperties': {
                    'pageObjectId': slide_id,
                    'size': {'height': {'magnitude': 100, 'unit': 'PT'}, 'width': {'magnitude': 480, 'unit': 'PT'}},
                    'transform': {'scaleX': 1, 'scaleY': 1, 'translateX': 210, 'translateY': 370, 'unit': 'PT'}
                }
            }},
            {'insertText': {'objectId': textbox_id, 'text': summary_text}}
        ]
        all_requests.extend(slide_requests)

    if len(all_requests) > 1:
        slides_service.presentations().batchUpdate(presentationId=presentation_id, body={'requests': all_requests}).execute()

    return f"https://docs.google.com/presentation/d/{presentation_id}/"

@app.route('/execute', methods=['POST'])
def execute():
    """
    Main action logic. Receives a webhook from Looker, retrieves credentials
    from the webhook payload, and executes the action.
    """
    print("--- EXECUTE: Action execution started. ---")
    
    try:
        req_data = request.get_json()
        print(f"--- EXECUTE: Received request data with keys: {list(req_data.keys())}")
        
        form_params = req_data.get('form_params', {})
        print(f"--- EXECUTE: Content of form_params: {form_params}")

        # The user's Google credentials are now manually pasted into this field.
        # We need to safely parse them.
        state_json = form_params.get('google_credentials_json')
        credentials = None
        if state_json:
            try:
                creds_data = json.loads(state_json)
                credentials = google.oauth2.credentials.Credentials(**creds_data)
                print("--- EXECUTE: Successfully loaded credentials from state. ---")
            except (json.JSONDecodeError, TypeError) as e:
                print(f"--- EXECUTE FAILED: Could not parse credentials from state: {e} ---", file=sys.stderr)
                msg = "Authentication data is corrupt. Please re-run the action and re-authenticate with Google."
                return jsonify({'looker': {'success': False, 'message': msg}})

        if not credentials:
            msg = "Authentication missing. Please generate and paste your Google credentials into the action form."
            print(f"--- EXECUTE FAILED: {msg} ---")
            return jsonify({'looker': {'success': False, 'message': msg}})

        # --- Robustly determine the Dashboard ID ---
        dashboard_id = None
        
        # The 'scheduled_plan' key is present for both scheduled and interactive sends.
        # The most reliable way to get the ID is directly from this object.
        if 'scheduled_plan' in req_data and req_data['scheduled_plan']:
            plan = req_data['scheduled_plan']
            if 'dashboard_id' in plan and plan['dashboard_id']:
                dashboard_id = plan['dashboard_id']
                print(f"--- EXECUTE: Found dashboard_id in scheduled_plan: {dashboard_id} ---")

        # If not found in the plan, fall back to parsing the URL. This is less reliable.
        if not dashboard_id and 'scheduled_plan' in req_data and req_data['scheduled_plan']:
            looker_url = req_data['scheduled_plan'].get('url')
            if looker_url:
                print(f"--- EXECUTE: dashboard_id not in plan, parsing URL: {looker_url} ---")
                from urllib.parse import urlparse
                path = urlparse(looker_url).path
                try:
                    dashboard_id = path.strip('/').split('/')[-1]
                except (ValueError, IndexError):
                    dashboard_id = None

        if not dashboard_id:
            print("--- EXECUTE FAILED: Could not determine dashboard ID from Looker request. ---", file=sys.stderr)
            return jsonify({'looker': {'success': False, 'message': 'Could not determine dashboard URL from Looker request.'}}), 400

        # 1. Initialize Looker SDK from environment variables
        print("--- EXECUTE: Initializing Looker SDK. ---")
        sdk = looker_sdk.init40()

        # By default, the Looker API doesn't return nested objects like the
        # query for each dashboard element. We must explicitly request all
        # the fields we need to ensure we get the query IDs for rendering.
        # This includes fetching the query from saved Looks (for UDDs) and from
        # the result_maker (for LookML dashboards).
        # We request the full nested objects (query, look, result_maker, and
        # dashboard_filters) to let the SDK handle parsing, which is more robust
        # than specifying deep nested fields. We also request `type` for better logging.
        DASHBOARD_FIELDS = "id,title,dashboard_filters,dashboard_elements(id,title,type,query,look,result_maker)"
        dashboard = sdk.dashboard(dashboard_id=dashboard_id, fields=DASHBOARD_FIELDS)
        print(f"--- EXECUTE: Fetched dashboard titled '{dashboard.title}'. ---")

        dashboard_filters = dashboard.dashboard_filters or []
        filter_summary = "\n".join([f"{f.title}: {f.default_value}" for f in dashboard_filters if f.default_value])
        print(f"--- EXECUTE: Found {len(dashboard_filters)} filters. Summary: '{filter_summary[:70]}...' ---")

        # 2. Process all dashboard elements: render, summarize, and encode.
        elements = dashboard.dashboard_elements or []
        print(f"--- EXECUTE: Found {len(elements)} total elements on dashboard. ---")
        processed_elements = _process_dashboard_elements(sdk, elements)
        print(f"--- EXECUTE: Successfully processed {len(processed_elements)} dashboard tiles. ---")

        if not processed_elements:
             print("--- EXECUTE: No visualizations found. Exiting successfully. ---")
             return jsonify({'looker': {'success': True, 'message': 'Dashboard has no visualizations to process.'}})

        # 3. Create Google Slides Presentation
        presentation_url = _create_slides_presentation(credentials, dashboard.title, processed_elements, filter_summary)

        # The response to Looker must be wrapped in a 'looker' object.
        response_payload = {'looker': {'success': True, 'message': f'Slides presentation created: {presentation_url}'}}
        print(f"--- EXECUTE: Sending success response to Looker: {response_payload} ---")
        return jsonify(response_payload)

    except Exception as e:
        print(f"--- EXECUTE FAILED: An unexpected error occurred: {e}", file=sys.stderr)
        # The response to Looker must be wrapped in a 'looker' object.
        error_response = {'looker': {'success': False, 'message': f'An error occurred: {str(e)}'}}
        print(f"--- EXECUTE: Sending failure response to Looker: {error_response} ---")
        return jsonify(error_response), 500

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 8081))
    # Use '0.0.0.0' to make the server accessible externally (needed for Looker Action Hub).
    app.run(host='0.0.0.0', port=port, debug=True)
