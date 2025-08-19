"""
Dataclasses for modeling the Looker Action API.

Based on the official documentation:
https://github.com/looker-open-source/actions/blob/main/docs/action_api.md
"""

from dataclasses import dataclass
from typing import List, Optional, Literal


@dataclass
class FormFieldOption:
    """Represents an option in a 'select' form field."""
    name: str
    label: str


@dataclass
class FormField:
    """Represents a field in an action form."""
    name: str
    type: Literal["text", "textarea", "select", "oauth_link", "oauth_link_google"]
    label: Optional[str] = None
    description: Optional[str] = None
    default: Optional[str] = None
    required: bool = False
    options: Optional[List[FormFieldOption]] = None
    oauth_url: Optional[str] = None

    def __post_init__(self):
        if self.type == "select" and self.options is None:
            raise ValueError("`options` must be provided for `type='select'`")
        if self.type == "oauth_link" and self.oauth_url is None:
            raise ValueError("`oauth_url` must be provided for `type='oauth_link'`")


@dataclass
class RequiredField:
    """Specifies a required field tag for an action."""
    tag: Optional[str] = None
    any_tag: Optional[List[str]] = None


@dataclass
class Param:
    """Represents a user-defined parameter for the action."""
    name: str
    label: str
    required: bool
    sensitive: bool


@dataclass
class Integration:
    """Represents a single action integration."""
    name: str
    label: str
    description: str
    supported_action_types: List[Literal["query", "dashboard", "cell"]]
    url: Optional[str] = None
    icon_data_uri: Optional[str] = None
    form_url: Optional[str] = None
    form: Optional[List[FormField]] = None
    supported_formats: Optional[List[Literal[
        "txt", "csv", "inline_json", "json", "json_detail", "json_label",
        "html", "xlsx", "wysiwyg_png", "wysiwyg_jpg", "wysiwyg_pdf"
    ]]] = None
    supported_formattings: Optional[Literal["formatted", "unformatted"]] = None
    supported_visualization_formattings: Optional[Literal["apply", "noapply"]] = None
    supported_download_settings: Optional[List[Literal["push", "url"]]] = None
    stateful: bool = False
    uses_oauth: bool = False
    delegate_oauth: bool = False
    required_fields: Optional[List[RequiredField]] = None
    params: Optional[List[Param]] = None

    def __post_init__(self):
        if self.url is None and self.form_url is None:
            raise ValueError("Either `url` or `form_url` must be provided.")


@dataclass
class ActionHubResponse:
    """Represents the top-level response for the Action Hub discovery request."""
    label: str
    integrations: List[Integration]
