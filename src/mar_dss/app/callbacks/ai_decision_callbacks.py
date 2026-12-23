"""Dash callbacks for the AI-Powered Analysis sub-tab (prompt builder only).

In-app Gemini API generation has been removed; users build and copy prompts
for an external AI model.
"""

import dash
import dash_bootstrap_components as dbc
from dash import Input, Output, State, html

import mar_dss.app.utils.data_storage as dash_storage
from mar_dss.app.callbacks.ai_engineering_decision import (
    build_engineering_decision_prompt,
    summarize_project_context,
)

data_storage = dash_storage


def setup_ai_decision_callbacks(app):
    """Register callbacks for AI-Powered Analysis sub-tab."""

    @app.callback(
        [
            Output("ai-decision-prompt-display", "value"),
            Output("ai-decision-prompt-feedback", "children"),
        ],
        Input("build-ai-decision-prompt-btn", "n_clicks"),
        prevent_initial_call=True,
    )
    def build_ai_decision_prompt_display(n_clicks):
        if not n_clicks:
            return dash.no_update, dash.no_update

        # Located by the Recharge Site marker coordinates (Overview map).
        context = summarize_project_context()
        if not context.get("recharge_site_coordinates"):
            return "", dbc.Alert(
                "Place the Recharge Site marker on the Overview map so the prompt can use "
                "its coordinates, then build the prompt again.",
                color="warning",
                className="py-2 mb-0 small",
            )

        prompt = build_engineering_decision_prompt(context)
        feedback = html.Small(
            "Prompt ready with full project context. Click Copy Prompt, then paste it into your preferred AI model.",
            className="text-success",
        )
        return prompt, feedback

    app.clientside_callback(
        """
        function(n_clicks, prompt_text) {
            if (!n_clicks) {
                return window.dash_clientside.no_update;
            }
            if (!prompt_text) {
                return "Build the prompt first, then click Copy Prompt.";
            }
            navigator.clipboard.writeText(prompt_text).catch(function() {});
            return "Prompt copied to clipboard.";
        }
        """,
        Output("ai-decision-prompt-feedback", "children", allow_duplicate=True),
        Input("copy-ai-decision-prompt-btn", "n_clicks"),
        State("ai-decision-prompt-display", "value"),
        prevent_initial_call=True,
    )
