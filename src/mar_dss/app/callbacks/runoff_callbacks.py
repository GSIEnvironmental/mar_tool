"""
Callbacks for the Runoff Calculator tab.
"""

import contextlib
import json
import logging
import os
import shutil
import tempfile

import dash
import dash_bootstrap_components as dbc
import dash_leaflet as dl
import geopandas as gpd
import numpy as np
import osmnx as ox
import pandas as pd
import plotly.graph_objects as go
import requests
from dash import ALL, Input, Output, State, dash_table, dcc, html
from scipy.special import exp1

import mar_dss.app.utils.data_storage as dash_storage
from mar_dss.app.utils.excel_table import (
    build_param_value_table,
    build_table_legend,
    datatable_base_style_cell,
    datatable_base_style_header,
    datatable_column_styles,
    datatable_computed_data_style,
    rows_from_param_inputs,
    wrap_table_with_legend,
)
from mar_dss.app.utils.tab_tooltips import TOOLTIPS_ENABLED
from mar_dss.app.utils.web_services import USER_AGENT, nominatim_get
from mar_dss.pfdf.data.noaa.atlas14 import download

# Make osmnx send our User-Agent too.
ox.settings.http_user_agent = USER_AGENT


logger = logging.getLogger(__name__)


try:
    from mar_dss.app.components.overview_tab import DEFAULT_OVERVIEW_MAP_LAT, DEFAULT_OVERVIEW_MAP_LON
    from mar_dss.app.components.runoff_calculator_tab import (
        _project_location_map_center,
    )
except ImportError:
    from ..components.overview_tab import DEFAULT_OVERVIEW_MAP_LAT, DEFAULT_OVERVIEW_MAP_LON
    from ..components.runoff_calculator_tab import (
        _project_location_map_center,
    )
df = pd.DataFrame()


def _download_progress_banner(message):
    """Spinner + message shown while streams/watershed downloads run."""
    return dbc.Alert(
        [
            dbc.Spinner(
                size="sm",
                color="primary",
                type="border",
                spinner_class_name="me-2",
            ),
            html.Strong(message),
        ],
        color="info",
        className="py-2 mb-0 d-flex align-items-center",
    )


def _compute_composite_cn_rows(table_data, selected_option):
    """Fill Composite CN on a Parameter/Value row list; returns updated copy."""
    updated = [row.copy() for row in (table_data or [])]
    if not updated or not selected_option:
        return updated
    if selected_option == "1A" and len(updated) >= 4:
        try:
            m11 = float(updated[0]["Value"]) if updated[0]["Value"] != "" else 0
            m12 = float(updated[1]["Value"]) if updated[1]["Value"] != "" else 0
            m13 = float(updated[2]["Value"]) if updated[2]["Value"] != "" else 0
            updated[3]["Value"] = round(((m11 * m13) + (m12 * (100 - m13))) / 100, 2)
        except (ValueError, TypeError, IndexError):
            updated[3]["Value"] = 0
    elif selected_option == "1B" and len(updated) >= 5:
        try:
            p11 = float(updated[0]["Value"]) if updated[0]["Value"] != "" else 0
            p12 = float(updated[1]["Value"]) if updated[1]["Value"] != "" else 0
            p13 = float(updated[2]["Value"]) if updated[2]["Value"] != "" else 20
            p14 = float(updated[3]["Value"]) if updated[3]["Value"] != "" else 1
            first_part = ((p11 * p13) + (p12 * (100 - p13))) / 100
            second_part = ((p14 / 100) * p13 * (first_part - p12)) / 100
            updated[4]["Value"] = round(first_part - second_part, 2)
        except (ValueError, TypeError, IndexError):
            updated[4]["Value"] = 0
    return updated


def _composite_cn_excel_table(table_data):
    computed = {"Composite CN"}
    editable = {
        str(row.get("Parameter", "")) for row in (table_data or []) if str(row.get("Parameter", "")) not in computed
    }
    return wrap_table_with_legend(
        build_param_value_table(
            table_data or [],
            input_type="composite-cn-value",
            readonly_params=computed,
            input_highlight_params=editable,
            computed_highlight_params=computed,
        ),
    )


RUNOFF_CALC_EDITABLE_PARAMS = (
    "Area (acres)",
    "24-hour Rainfall (inches)",
    "Initial Abstraction",
)

RUNOFF_CALC_COMPUTED_PARAMS = (
    "Composite Curve Number",
    "Maximum Potential Storage (inches)",
    "Runoff Depth (inches)",
    "Runoff/Precipitation Ratio",
    "Runoff Volume (ft3)",
)


def _runoff_calc_excel_table(table_data):
    return wrap_table_with_legend(
        build_param_value_table(
            table_data or [],
            input_type="runoff-calc-value",
            readonly_params=RUNOFF_CALC_COMPUTED_PARAMS,
            input_highlight_params=RUNOFF_CALC_EDITABLE_PARAMS,
            computed_highlight_params=RUNOFF_CALC_COMPUTED_PARAMS,
        ),
    )


_RUNOFF_NEGATIVE_INPUT_ALERT = dbc.Alert(
    "Water Source: negative values are not allowed. All table input values must be zero or greater.",
    color="danger",
    className="py-2 small mb-2",
)


def _param_input_values_have_negative(values) -> bool:
    """True if any editable table input is a finite number less than zero."""
    for raw in values or []:
        if raw is None or raw == "":
            continue
        try:
            if float(raw) < 0:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _recompute_runoff_dependent_values(table_data):
    """Recalculate storage/depth/ratio/volume from Area, CN, rainfall, abstraction."""
    updated_data = [row.copy() for row in (table_data or [])]
    composite_cn = None
    rainfall = None
    max_potential_storage = None
    initial_abstraction = None
    runoff_depth = None
    area = None

    for row in updated_data:
        param = row.get("Parameter")
        try:
            value = float(row.get("Value", 0))
        except (ValueError, TypeError):
            continue
        if param == "Composite Curve Number":
            composite_cn = value
        elif param == "24-hour Rainfall (inches)":
            rainfall = value
        elif param == "Maximum Potential Storage (inches)":
            max_potential_storage = value
        elif param == "Initial Abstraction":
            initial_abstraction = value
        elif param == "Runoff Depth (inches)":
            runoff_depth = value
        elif param == "Area (acres)":
            area = value

    if composite_cn is not None and composite_cn > 0:
        max_potential_storage = (1000 / composite_cn) - 10
        for row in updated_data:
            if row.get("Parameter") == "Maximum Potential Storage (inches)":
                row["Value"] = round(max_potential_storage, 2)
                break

    if rainfall is not None and initial_abstraction is not None and max_potential_storage is not None:
        numerator = (rainfall - (initial_abstraction * max_potential_storage)) ** 2
        denominator = rainfall + ((1 - initial_abstraction) * max_potential_storage)
        runoff_depth = numerator / denominator if denominator > 0 else 0
        for row in updated_data:
            if row.get("Parameter") == "Runoff Depth (inches)":
                row["Value"] = round(runoff_depth, 2)
                break

    if runoff_depth is not None and rainfall is not None and rainfall > 0:
        runoff_precip_ratio = runoff_depth / rainfall
        for row in updated_data:
            if row.get("Parameter") == "Runoff/Precipitation Ratio":
                row["Value"] = round(runoff_precip_ratio, 2)
                break

    if runoff_depth is not None and area is not None:
        runoff_volume = runoff_depth * (area * 43560 / 12)
        for row in updated_data:
            if row.get("Parameter") == "Runoff Volume (ft3)":
                row["Value"] = round(runoff_volume, 2)
                break

    return updated_data


def _runoff_rows_equal(a, b):
    if not a or not b or len(a) != len(b):
        return False
    for ra, rb in zip(a, b, strict=True):
        if ra.get("Parameter") != rb.get("Parameter"):
            return False
        try:
            if abs(float(ra.get("Value", 0) or 0) - float(rb.get("Value", 0) or 0)) > 1e-9:
                return False
        except (TypeError, ValueError):
            if ra.get("Value") != rb.get("Value"):
                return False
    return True


def get_monthly_rain(latitude, longitude):
    START_YEAR = 1981
    END_YEAR = 2021
    API_URL = "https://power.larc.nasa.gov/api/temporal/climatology/point"
    PARAMETERS = "PRECTOTCORR"
    COMMUNITY = "AG"  # Agroclimatology community, provides standard units (mm/day)
    TIME_FRAME = "ANNUAL"

    # 2. Construct the API call URL
    payload = {
        "parameters": PARAMETERS,
        "community": COMMUNITY,
        "latitude": latitude,
        "longitude": longitude,
        "start": START_YEAR,
        "end": END_YEAR,
        "format": "JSON",
    }

    # 3. Make the API request
    try:
        response = requests.get(API_URL, params=payload, timeout=10)
        response.raise_for_status()  # Raise an HTTPError for bad responses (4xx or 5xx)
        data = response.json()
        all_data = list(data["properties"]["parameter"]["PRECTOTCORR"].values())
        annual_data = all_data[-1] * 365.25 / 25.4
        monthly_data = np.array(all_data[0:12]) * 30.4375 / 25.4
        df = pd.DataFrame(columns=["Month", "Rain (inches)"])
        df["Month"] = [
            "January",
            "February",
            "March",
            "April",
            "May",
            "June",
            "July",
            "August",
            "September",
            "October",
            "November",
            "December",
        ]
        df["Rain (inches)"] = monthly_data

        return df

    except requests.exceptions.RequestException as e:
        logger.error(f"Error fetching data: {e}")
    except KeyError:
        logger.error(
            "Error: Could not find the expected data structure in the API response. The parameter or time frame "
            "might be incorrect.",
        )


class RainStatisticsError(Exception):
    """NOAA Atlas 14 returned no rain statistics; the message says why."""


def get_rain_data(lat, lon):
    """Get rain data from NOAA Atlas 14 and return as DataFrame.

    Raises RainStatisticsError with NOAA's own message when NOAA has no data for
    the location (for example "Selected location is not within a project area").
    """
    # Download into a private temporary folder: the app's working folder may not be
    # writable, and on a shared server two users would otherwise overwrite each
    # other's file (the file name is the same for every request).
    tmp_dir = tempfile.mkdtemp(prefix="noaa_atlas14_")
    try:
        file_path = download(lat=lat, lon=lon, units="english", data="depth", parent=tmp_dir, overwrite=True)
        with open(file_path) as fidr:
            lines = fidr.readlines()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    # NOAA answers an unsupported location with a short script, e.g.
    #   result = 'none';  ErrorMsg = 'Error 3.0: Selected location is not within a project area';
    for line in lines:
        if "ErrorMsg" in line:
            message = line.split("=", 1)[-1].strip().strip(";").strip().strip("'\"")
            raise RainStatisticsError(message or "NOAA returned no data for this location.")

    readdata = False
    readheader = False
    data = []
    for line in lines:
        if "PRECIPITATION FREQUENCY ESTIMATES" in line:
            readdata = True
            readheader = True
            continue

        if readdata:
            if readheader:
                header = [hval.strip() for hval in line.split(",")]
                readheader = False
                continue
            parts = line.split(",")
            duration = parts[0]
            if duration.strip() == "":
                break
            frequency = [float(fval) for fval in parts[1:]]
            record = [duration] + frequency
            data.append(record)
    df_rain = pd.DataFrame(data, columns=header)
    return df_rain


def get_streams_near_point(lat, lon, distance_m=16093):
    """Find streams within specified distance of a point"""
    try:
        logger.debug(f"Searching for streams near: {lat}, {lon}")
        # Download waterway features using osmnx features module
        gdf_waterways = ox.features_from_point(center_point=(lat, lon), dist=distance_m, tags={"waterway": True})

        # Filter for stream-like features
        stream_types = ["stream", "river", "canal", "drain", "ditch"]
        waterways = gdf_waterways[gdf_waterways["waterway"].isin(stream_types)]

        logger.debug(f"Found {len(waterways)} waterway features")
        return waterways
    except Exception as e:
        logger.error(f"Error finding streams: {e}")
        return gpd.GeoDataFrame(columns=["geometry"])


def streams_to_geojson(streams):
    """Convert streams GeoDataFrame to GeoJSON"""
    if streams is None or streams.empty:
        logger.debug("No streams to convert to GeoJSON")
        return {}

    # Convert to GeoJSON
    geojson = json.loads(streams.to_json())
    logger.debug(f"Converted {len(geojson.get('features', []))} features to GeoJSON")
    return geojson


SS_DELINEATE_BASE = "https://streamstats.usgs.gov/ss-delineate/v1"
SS_HYDRO_BASE = "https://streamstats.usgs.gov/ss-hydro/v1"

_STATE_NAME_TO_ABBR = {
    "Alabama": "AL",
    "Alaska": "AK",
    "Arizona": "AZ",
    "Arkansas": "AR",
    "California": "CA",
    "Colorado": "CO",
    "Connecticut": "CT",
    "Delaware": "DE",
    "Florida": "FL",
    "Georgia": "GA",
    "Hawaii": "HI",
    "Idaho": "ID",
    "Illinois": "IL",
    "Indiana": "IN",
    "Iowa": "IA",
    "Kansas": "KS",
    "Kentucky": "KY",
    "Louisiana": "LA",
    "Maine": "ME",
    "Maryland": "MD",
    "Massachusetts": "MA",
    "Michigan": "MI",
    "Minnesota": "MN",
    "Mississippi": "MS",
    "Missouri": "MO",
    "Montana": "MT",
    "Nebraska": "NE",
    "Nevada": "NV",
    "New Hampshire": "NH",
    "New Jersey": "NJ",
    "New Mexico": "NM",
    "New York": "NY",
    "North Carolina": "NC",
    "North Dakota": "AND",
    "Ohio": "OH",
    "Oklahoma": "OK",
    "Oregon": "OR",
    "Pennsylvania": "PA",
    "Rhode Island": "RI",
    "South Carolina": "SC",
    "South Dakota": "SD",
    "Tennessee": "TN",
    "Texas": "TX",
    "Utah": "UT",
    "Vermont": "VT",
    "Virginia": "VA",
    "Washington": "WA",
    "West Virginia": "WV",
    "Wisconsin": "WI",
    "Wyoming": "WY",
    "District of Columbia": "DC",
}


def _get_state_from_coords(lat, lon):
    """Resolve a US state abbreviation from WGS84 lat/lon.

    Tries FCC first (legacy), then Census Geocoder, then Nominatim. The FCC
    census/area endpoint has intermittently returned server auth failures
    (HTTP 400 / ClientAuthentication), so fallbacks keep StreamStats working.
    """
    errors = []

    # 1) FCC Census Area API (historically used; may be down)
    try:
        resp = requests.get(
            "https://geo.fcc.gov/api/census/area",
            params={"lat": lat, "lon": lon, "format": "json"},
            timeout=15,
        )
        resp.raise_for_status()
        results = resp.json().get("results", [])
        if results and results[0].get("state_code"):
            return results[0]["state_code"]
        errors.append("FCC returned no state_code")
    except Exception as exc:
        errors.append(f"FCC: {exc}")

    # 2) US Census Bureau coordinate geocoder
    try:
        resp = requests.get(
            "https://geocoding.geo.census.gov/geocoder/geographies/coordinates",
            params={
                "x": lon,
                "y": lat,
                "benchmark": "Public_AR_Current",
                "vintage": "Current_Current",
                "format": "json",
            },
            timeout=20,
        )
        resp.raise_for_status()
        geos = resp.json().get("result", {}).get("geographies", {})
        states = geos.get("States") or geos.get("State") or []
        if states:
            abbr = states[0].get("STUSAB") or states[0].get("STUSPS")
            if abbr:
                return str(abbr).upper()
        errors.append("Census geocoder returned no STUSAB")
    except Exception as exc:
        errors.append(f"Census: {exc}")

    # 3) OpenStreetMap Nominatim reverse geocode
    try:
        resp = nominatim_get(
            "https://nominatim.openstreetmap.org/reverse",
            params={"lat": lat, "lon": lon, "format": "json"},
            timeout=20,
        )
        resp.raise_for_status()
        address = resp.json().get("address") or {}
        state_name = address.get("state")
        country = (address.get("country_code") or "").lower()
        if country and country != "us":
            raise ValueError(f"Point is outside the US ({country})")
        if state_name:
            abbr = _STATE_NAME_TO_ABBR.get(state_name)
            if abbr:
                return abbr
            if len(state_name) == 2:
                return state_name.upper()
        errors.append("Nominatim returned no usable state")
    except Exception as exc:
        errors.append(f"Nominatim: {exc}")

    raise ValueError(f"Could not determine state for coordinates ({lat}, {lon}). " + " | ".join(errors))


def _delineate_watershed(region, lat, lon):
    """Call SS-Delineate once and return its SS-Hydro delineation response.

    The response holds the pour point and the watershed polygon (WGS84) and is the
    input that SS-Hydro's /basin-characteristics/calculate endpoint expects.
    (USGS's one-step SS-Hydro calculate-using-ssdelineate endpoint broke in 2026:
    it returns HTTP 500 because SS-Hydro calls an SS-Delineate URL that no longer
    exists, so the app now makes the two calls itself.)
    """
    url = f"{SS_DELINEATE_BASE}/delineate/sshydro/{region}"
    resp = requests.get(url, params={"lat": lat, "lon": lon}, timeout=120)
    resp.raise_for_status()
    return resp.json()


def _watershed_geojson(delineation):
    """Pull the pour point and watershed polygon out of a delineation as one GeoJSON FeatureCollection."""
    features = []
    groups = (((delineation or {}).get("bcrequest") or {}).get("wsresp") or {}).get("featurecollection") or []
    for group in groups:
        for item in group if isinstance(group, list) else [group]:
            collection = (item or {}).get("feature") or {}
            features.extend(f for f in collection.get("features") or [] if f and f.get("geometry"))
    return {"type": "FeatureCollection", "features": features}


def _get_basin_characteristics(delineation):
    """Call SS-Hydro to compute basin characteristics for a delineated watershed.

    Returns a list of dicts with keys: name, description, code, unit, value.
    """
    url = f"{SS_HYDRO_BASE}/basin-characteristics/calculate"
    resp = requests.post(url, json=delineation, timeout=120)
    resp.raise_for_status()
    return resp.json()


def _web_service_error_text(exc):
    """Short, readable reason for a failed web service call."""
    if isinstance(exc, requests.exceptions.Timeout):
        return "the USGS StreamStats service took too long to answer. Try again in a minute."
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "the USGS StreamStats service couldn't be reached. Check the internet connection."
    if isinstance(exc, requests.exceptions.HTTPError) and exc.response is not None:
        detail = ""
        try:
            detail = exc.response.json().get("detail") or ""
        except ValueError:
            detail = (exc.response.text or "")[:200]
        return f"USGS StreamStats returned HTTP {exc.response.status_code}. {detail}".strip()
    return str(exc)


MONTHS_SHORT = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
MONTH_FULL_TO_SHORT = {
    "January": "Jan",
    "February": "Feb",
    "March": "Mar",
    "April": "Apr",
    "May": "May",
    "June": "Jun",
    "July": "Jul",
    "August": "Aug",
    "September": "Sep",
    "October": "Oct",
    "November": "Nov",
    "December": "Dec",
}


def _monthly_runoff_volumes_to_flow_list(monthly_runoff_records):
    """Convert monthly runoff table rows to Jan–Dec flow values (ft³/month)."""
    by_month = {}
    for row in monthly_runoff_records:
        month = row.get("Month")
        short = MONTH_FULL_TO_SHORT.get(month) or month
        if short not in MONTHS_SHORT:
            continue
        try:
            by_month[short] = float(row.get("Runoff Volume (ft3/month)", row.get("Runoff Volume (ft3)", 0)) or 0)
        except (TypeError, ValueError):
            by_month[short] = 0.0
    return [by_month.get(month, 0.0) for month in MONTHS_SHORT]


def _sync_runoff_volumes_to_monthly_flow():
    """Copy monthly Runoff Volume (ft3/month) into monthly_flow storage."""
    saved_data = dash_storage.get_data("monthly_runoff_table")
    if not saved_data:
        return None
    monthly_flows = _monthly_runoff_volumes_to_flow_list(saved_data)
    dash_storage.set_data("monthly_flow", monthly_flows)
    return dict(zip(MONTHS_SHORT, monthly_flows, strict=True))


def _monthly_runoff_from_rain(monthly_rain, runoff_table_data, rain_events_per_month):
    """Add runoff depth and volume columns to a monthly rain table.

    Uses the Composite Curve Number and Area (acres) from the Runoff Calculations
    table. Each month's rain is split into equal storms (rain events per month) and
    each storm's runoff is computed with the curve number method (lambda = 0.05).
    Returns a new DataFrame; the input is not changed.
    """
    monthly_rain = monthly_rain.copy()
    cn = _param_from_runoff_table(runoff_table_data, "Composite Curve Number", 50) or 50
    area = _param_from_runoff_table(runoff_table_data, "Area (acres)", 0) or 0
    try:
        events = float(rain_events_per_month)
    except (TypeError, ValueError):
        events = 3.0
    if not events > 0:
        events = 3.0

    runoff_volume = []
    runoff_depth = []
    for p_monthly in monthly_rain["Rain (inches)"]:
        p = float(p_monthly or 0) / events
        if p > 0 and cn > 0:
            s = (1000.0 / cn) - 10
            lambda005 = 0.05
            term1 = (p - s) * np.exp(-1.0 * lambda005 * (s / p))
            term2 = (s * s / p) * np.exp(((1 - lambda005) * s) / p) * exp1(s / p)
            runoff_volume.append(round(area * (43560 / 12) * (term1 + term2) * events, 1))
            runoff_depth.append(round((term1 + term2) * events, 3))
        else:
            runoff_volume.append(0)
            runoff_depth.append(0)

    monthly_rain["Rain (inches)"] = monthly_rain["Rain (inches)"].astype(float).round(3)
    monthly_rain["Runoff depth (inches)"] = runoff_depth
    monthly_rain["Runoff Volume (ft3/month)"] = runoff_volume
    return monthly_rain


def _param_from_runoff_table(table_data, parameter, default=None):
    """Read a numeric Parameter/Value from the runoff calculations table."""
    for row in table_data or []:
        if row.get("Parameter") == parameter:
            try:
                return float(row.get("Value", default))
            except (TypeError, ValueError):
                return default
    return default


def build_monthly_runoff_calc_summary(table_data, rain_events, lat, lon):
    """Explain which CN, events, area, and site drive section (B) calculations."""
    cn = _param_from_runoff_table(table_data, "Composite Curve Number")
    area = _param_from_runoff_table(table_data, "Area (acres)")
    try:
        events = float(rain_events) if rain_events is not None else None
    except (TypeError, ValueError):
        events = None
    try:
        lat_f = float(lat) if lat is not None else None
        lon_f = float(lon) if lon is not None else None
    except (TypeError, ValueError):
        lat_f, lon_f = None, None

    cn_txt = f"{cn:g}" if cn is not None else "—"
    events_txt = f"{events:g}" if events is not None else "—"
    area_txt = f"{area:g}" if area is not None else "—"
    if lat_f is not None and lon_f is not None:
        site_txt = f"{lat_f:.5f}, {lon_f:.5f}"
    else:
        site_txt = "—"

    return html.P(
        [
            "This calculation is based on the composite curve number computed above (",
            html.Strong(f"CN = {cn_txt}"),
            "), number of rain events per month (",
            html.Strong(events_txt),
            "), watershed area (",
            html.Strong(f"{area_txt} acres"),
            "). Average precipitation is downloaded automatically from NASA POWER for this site (",
            html.Strong(site_txt),
            ").",
        ],
        className="mb-0",
    )


def setup_runoff_callbacks(app):
    """Register callbacks related to the runoff calculator tab."""
    logger.debug("Setting up runoff callbacks...")

    # Client-side callback to resize map when tab becomes active
    app.clientside_callback(
        """
        function(activeTab) {
            if (activeTab === "rainfall-watershed-tab") {
                setTimeout(function() {
                    try {
                        window.dispatchEvent(new Event("resize"));
                    } catch (e) {
                        var evt = document.createEvent("UIEvents");
                        evt.initUIEvent("resize", true, false, window, 0);
                        window.dispatchEvent(evt);
                    }
                }, 100);
            }
            return window.dash_clientside.no_update;
        }
        """,
        Output("runoff-map", "id", allow_duplicate=True),  # dummy output
        Input("runoff-calculator-tabs", "active_tab"),
        prevent_initial_call=True,
    )

    @app.callback(
        Output("curve-number-selection-modal", "is_open"),
        [
            Input("open-curve-number-modal-btn", "n_clicks"),
            Input("curve-number-modal-done-btn", "n_clicks"),
        ],
        State("curve-number-selection-modal", "is_open"),
        prevent_initial_call=True,
    )
    def toggle_curve_number_selection_modal(open_clicks, done_clicks, is_open):
        """Open or close the Select Curve Number popup."""
        ctx = dash.callback_context
        if not ctx.triggered:
            return dash.no_update
        trigger = ctx.triggered[0]["prop_id"].split(".")[0]
        if trigger == "open-curve-number-modal-btn":
            return True
        if trigger == "curve-number-modal-done-btn":
            return False
        return bool(is_open)

    def _register_help_modal(modal_id, open_id, close_id):
        @app.callback(
            Output(modal_id, "is_open"),
            [Input(open_id, "n_clicks"), Input(close_id, "n_clicks")],
            prevent_initial_call=True,
        )
        def _toggle_help_modal(open_clicks, close_clicks):
            """Open the help popup from its ? button; close it from Close."""
            return dash.callback_context.triggered_id == open_id

    # Help popups for the Download Rain Statistics and Get Monthly Rainfall and Runoff buttons
    _register_help_modal("rain-statistics-help-modal", "rain-statistics-help-btn", "rain-statistics-help-close-btn")
    _register_help_modal("monthly-rain-help-modal", "monthly-rain-help-btn", "monthly-rain-help-close-btn")

    @app.callback(
        Output("runoff-calculations-help-modal", "is_open"),
        [
            Input("runoff-calculations-help-btn", "n_clicks"),
            Input("runoff-calculations-help-close-btn", "n_clicks"),
        ],
        State("runoff-calculations-help-modal", "is_open"),
        prevent_initial_call=True,
    )
    def toggle_runoff_calculations_help_modal(open_clicks, close_clicks, is_open):
        """Open or close the Runoff Calculations help popup."""
        ctx = dash.callback_context
        if not ctx.triggered:
            return dash.no_update
        trigger = ctx.triggered[0]["prop_id"].split(".")[0]
        if trigger == "runoff-calculations-help-btn":
            return True
        if trigger == "runoff-calculations-help-close-btn":
            return False
        return bool(is_open)

    @app.callback(
        Output("single-storm-runoff-help-modal", "is_open"),
        [
            Input("single-storm-runoff-help-btn", "n_clicks"),
            Input("single-storm-runoff-help-close-btn", "n_clicks"),
        ],
        State("single-storm-runoff-help-modal", "is_open"),
        prevent_initial_call=True,
    )
    def toggle_single_storm_runoff_help_modal(open_clicks, close_clicks, is_open):
        """Open or close the Runoff for Single Storm help popup."""
        ctx = dash.callback_context
        if not ctx.triggered:
            return dash.no_update
        trigger = ctx.triggered[0]["prop_id"].split(".")[0]
        if trigger == "single-storm-runoff-help-btn":
            return True
        if trigger == "single-storm-runoff-help-close-btn":
            return False
        return bool(is_open)

    @app.callback(
        Output("curve-number-selection-help-modal", "is_open"),
        [
            Input("curve-number-selection-help-btn", "n_clicks"),
            Input("curve-number-selection-help-close-btn", "n_clicks"),
        ],
        State("curve-number-selection-help-modal", "is_open"),
        prevent_initial_call=True,
    )
    def toggle_curve_number_selection_help_modal(open_clicks, close_clicks, is_open):
        """Open or close the Select Curve Numbers options help popup."""
        ctx = dash.callback_context
        if not ctx.triggered:
            return dash.no_update
        trigger = ctx.triggered[0]["prop_id"].split(".")[0]
        if trigger == "curve-number-selection-help-btn":
            return True
        if trigger == "curve-number-selection-help-close-btn":
            return False
        return bool(is_open)

    @app.callback(
        Output("composite-cn-help-modal", "is_open"),
        [
            Input("composite-cn-help-btn", "n_clicks"),
            Input("composite-cn-help-close-btn", "n_clicks"),
        ],
        State("composite-cn-help-modal", "is_open"),
        prevent_initial_call=True,
    )
    def toggle_composite_cn_help_modal(open_clicks, close_clicks, is_open):
        """Open or close the composite curve number table help popup."""
        ctx = dash.callback_context
        if not ctx.triggered:
            return dash.no_update
        trigger = ctx.triggered[0]["prop_id"].split(".")[0]
        if trigger == "composite-cn-help-btn":
            return True
        if trigger == "composite-cn-help-close-btn":
            return False
        return bool(is_open)

    @app.callback(
        Output("peak-runoff-help-modal", "is_open"),
        [
            Input("peak-runoff-help-btn", "n_clicks"),
            Input("peak-runoff-help-close-btn", "n_clicks"),
        ],
        State("peak-runoff-help-modal", "is_open"),
        prevent_initial_call=True,
    )
    def toggle_peak_runoff_help_modal(open_clicks, close_clicks, is_open):
        """Open or close the (A) Peak Runoff Calculations help popup."""
        ctx = dash.callback_context
        if not ctx.triggered:
            return dash.no_update
        trigger = ctx.triggered[0]["prop_id"].split(".")[0]
        if trigger == "peak-runoff-help-btn":
            return True
        if trigger == "peak-runoff-help-close-btn":
            return False
        return bool(is_open)

    @app.callback(
        Output("monthly-runoff-recharge-help-modal", "is_open"),
        [
            Input("monthly-runoff-recharge-help-btn", "n_clicks"),
            Input("monthly-runoff-recharge-help-close-btn", "n_clicks"),
        ],
        State("monthly-runoff-recharge-help-modal", "is_open"),
        prevent_initial_call=True,
    )
    def toggle_monthly_runoff_recharge_help_modal(open_clicks, close_clicks, is_open):
        """Open or close the (B) Average monthly runoff for recharge help popup."""
        ctx = dash.callback_context
        if not ctx.triggered:
            return dash.no_update
        trigger = ctx.triggered[0]["prop_id"].split(".")[0]
        if trigger == "monthly-runoff-recharge-help-btn":
            return True
        if trigger == "monthly-runoff-recharge-help-close-btn":
            return False
        return bool(is_open)

    @app.callback(
        Output("watershed-info-help-modal", "is_open"),
        [
            Input("watershed-info-help-btn", "n_clicks"),
            Input("watershed-info-help-close-btn", "n_clicks"),
        ],
        State("watershed-info-help-modal", "is_open"),
        prevent_initial_call=True,
    )
    def toggle_watershed_info_help_modal(open_clicks, close_clicks, is_open):
        """Open or close the Watershed Information help popup."""
        ctx = dash.callback_context
        if not ctx.triggered:
            return dash.no_update
        trigger = ctx.triggered[0]["prop_id"].split(".")[0]
        if trigger == "watershed-info-help-btn":
            return True
        if trigger == "watershed-info-help-close-btn":
            return False
        return bool(is_open)

    @app.callback(
        Output("monthly-runoff-calc-summary", "children"),
        [
            Input("runoff-calculations-table", "data"),
            Input("rain-events-per-month", "value"),
            Input("runoff-single-storm-latitude", "value"),
            Input("runoff-single-storm-longitude", "value"),
        ],
        prevent_initial_call=False,
    )
    def update_monthly_runoff_calc_summary(table_data, rain_events, lat, lon):
        """Keep section (B) summary aligned with CN, events, area, and site coords."""
        data = table_data or dash_storage.get_data("runoff_calculations_table")
        events = rain_events
        if events is None:
            events = dash_storage.get_data("rain_events_per_month")
        if lat is None:
            lat = dash_storage.get_data("runoff_single_storm_latitude")
        if lon is None:
            lon = dash_storage.get_data("runoff_single_storm_longitude")
        return build_monthly_runoff_calc_summary(data, events, lat, lon)

    # Callback 1: Handle map clicks to update coordinates (exact same as open3.py)
    @app.callback(
        [
            Output("selected-latitude", "value"),
            Output("selected-longitude", "value"),
            Output("runoff-results", "children"),
        ],
        [Input("runoff-map", "clickData")],
        prevent_initial_call=False,
    )
    def update_coordinates_on_click(clickData):
        logger.debug(f"Callback triggered with: {clickData}")

        if clickData is None:
            # Initial load: match Project Location map center
            lat, lon, _ = _project_location_map_center()
            return (
                lat,
                lon,
                f"Map centered on Project Location: {lat:.4f}, {lon:.4f}",
            )

        # Extract coordinates from clickData (Leaflet format)
        lat = clickData["latlng"]["lat"]
        lon = clickData["latlng"]["lng"]

        # Return the new coordinates directly to the input fields
        return lat, lon, f"Map Click Coordinates: {lat:.4f}, {lon:.4f}"

    @app.callback(
        Output("selected-latitude", "value", allow_duplicate=True),
        Output("selected-longitude", "value", allow_duplicate=True),
        [
            Input("project-location-store", "data"),
            Input("optional-runoff-tabs", "active_tab"),
            Input("top-tabs", "active_tab"),
        ],
        prevent_initial_call=True,
    )
    def sync_watershed_map_center_from_project_location(_project_location, runoff_tab, top_tab):
        """Keep Watershed Information map center aligned with Project Location."""
        ctx = dash.callback_context
        if not ctx.triggered:
            return dash.no_update, dash.no_update

        trigger = ctx.triggered[0]["prop_id"].split(".")[0]
        # Tab switches: only sync when Watershed Information is visible.
        if trigger in ("optional-runoff-tabs", "top-tabs"):
            if top_tab != "water-source":
                return dash.no_update, dash.no_update
            if runoff_tab and runoff_tab != "runoff-calculator":  # Watershed Information tab
                return dash.no_update, dash.no_update

        lat, lon, _ = _project_location_map_center()
        return lat, lon

    # Callback 2: Update marker and map center based on input fields (exact same as open3.py)
    @app.callback(
        [Output("marker-layer", "children"), Output("runoff-map", "center")],
        [Input("selected-latitude", "value"), Input("selected-longitude", "value")],
        prevent_initial_call=False,
    )
    def update_marker_on_coordinate_change(lat, lon):
        if lat is None or lon is None:
            return [], dash.no_update

        marker = dl.Marker(
            position=[lat, lon],
            children=([dl.Tooltip(f"Selected: {lat:.4f}, {lon:.4f}")] if TOOLTIPS_ENABLED else []),
            icon={
                "iconUrl": "https://raw.githubusercontent.com/pointhi/leaflet-color-markers/master/img/marker-icon-red.png",
                "iconSize": [25, 41],
                "iconAnchor": [12, 41],
            },
        )

        # Center the map on the new coordinates when they change
        return [marker], [lat, lon]

    # Callback 3: Handle "Obtain nearby streams" button with working message
    @app.callback(
        [Output("stations-layer", "children"), Output("status-message", "children")],
        [Input("obtain-streams-btn", "n_clicks")],
        [State("selected-latitude", "value"), State("selected-longitude", "value")],
        prevent_initial_call=True,
        running=[
            (
                Output("status-message", "children"),
                _download_progress_banner("Downloading nearby stream information…"),
                html.Div(""),
            ),
            (Output("obtain-streams-btn", "disabled"), True, False),
        ],
    )
    def update_streams(n_clicks, lat, lon):
        if n_clicks and n_clicks > 0 and lat is not None and lon is not None:
            logger.debug(f"Searching streams for: {lat}, {lon}")

            # The distance is set in the function call to 16093 meters (approx 10 miles)
            streams = get_streams_near_point(lat, lon)
            geojson_data = streams_to_geojson(streams)

            if geojson_data and "features" in geojson_data and len(geojson_data["features"]) > 0:
                # Show completion message
                done_msg = html.Div("Done!", className="alert alert-success", role="alert")
                return [dl.GeoJSON(data=geojson_data, style={"color": "blue", "weight": 3, "opacity": 0.8})], done_msg
            else:
                # Show completion message even if no streams found
                done_msg = html.Div("Done! (No streams found)", className="alert alert-warning", role="alert")
                return [], done_msg

        return [], html.Div("")

    # Callback 4: Handle "Get Watershed Info" button with working message
    @app.callback(
        [
            Output("watershed-layer", "children"),
            Output("watershed-info-content", "children"),
            Output("status-message", "children", allow_duplicate=True),
        ],
        [Input("get-watershed-btn", "n_clicks")],
        [State("selected-latitude", "value"), State("selected-longitude", "value")],
        prevent_initial_call=True,
        running=[
            (
                Output("status-message", "children", allow_duplicate=True),
                _download_progress_banner("Downloading watershed information…"),
                html.Div(""),
            ),
            (Output("get-watershed-btn", "disabled"), True, False),
        ],
    )
    def get_watershed_info(n_clicks, lat, lon):
        if n_clicks and n_clicks > 0 and lat is not None and lon is not None:
            logger.debug(f"Getting watershed info for: {lat}, {lon}")

            # Get watershed data for the map
            try:
                region = _get_state_from_coords(lat, lon)
                logger.debug(f"Detected region/state: {region}")

                delineation = _delineate_watershed(region, lat, lon)
                watershed_geojson = _watershed_geojson(delineation)
                logger.debug(f"Watershed delineation returned {len(watershed_geojson.get('features', []))} features")
                if not any(f["geometry"].get("type") in ("Polygon", "MultiPolygon") for f in watershed_geojson["features"]):
                    raise ValueError(
                        "USGS StreamStats couldn't delineate a watershed at this point. Click on or right next "
                        "to a stream (use Find Streams) and try again."
                    )

                # Basin characteristics are a second call; if only that fails, still show the boundary.
                basin_error = None
                try:
                    basin_chars = _get_basin_characteristics(delineation)
                except Exception as bc_exc:
                    logger.error(f"Error getting basin characteristics: {bc_exc}")
                    basin_chars, basin_error = [], _web_service_error_text(bc_exc)
                logger.debug(f"Basin characteristics count: {len(basin_chars)}")

                df_data = []
                for par in basin_chars:
                    name = par.get("name", "")
                    description = par.get("description", "")
                    code = par.get("code", "")
                    unit = par.get("unit", "")
                    value = par.get("value", "")
                    logger.debug(f"Parameter: {name} = {value} {unit}")
                    df_data.append([name, description, code, unit, value])

                # Create DataFrame
                df = pd.DataFrame(df_data, columns=["Name", "Description", "Code", "Unit", "Value"])
                logger.debug(f"DataFrame created with {len(df)} rows")
                logger.debug(f"DataFrame columns: {df.columns.tolist()}")
                logger.debug(f"DataFrame data: {df.to_dict('records')}")

                # Create watershed layer for the map
                watershed_layer = dl.GeoJSON(
                    data=watershed_geojson,
                    style={"color": "red", "weight": 3, "opacity": 0.8, "fillOpacity": 0.2},
                )

                # Generate watershed table with error handling
                try:
                    if basin_error:
                        watershed_table = html.P(
                            "The watershed boundary is on the map, but its basin characteristics (including "
                            f"drainage area) couldn't be calculated: {basin_error}",
                            className="text-warning",
                        )
                    elif df.empty:
                        logger.warning("Watershed DataFrame is empty!")
                        watershed_table = html.P("No watershed parameters available", className="text-warning")
                    else:
                        watershed_table = dash_table.DataTable(
                            data=df.to_dict("records"),
                            columns=[{"name": i, "id": i} for i in df.columns],
                            style_cell=datatable_base_style_cell(),
                            style_header=datatable_base_style_header(),
                            style_data=datatable_computed_data_style(),
                            page_size=len(df),
                            sort_action="native",
                            filter_action="native",
                            export_format="csv",
                        )
                except Exception as table_error:
                    logger.error(f"Error creating watershed table: {table_error}")
                    watershed_table = html.P(f"Error creating table: {str(table_error)}", className="text-danger")

                logger.debug(f"Watershed table generated with {len(df)} rows")

                # Show completion message
                if basin_error:
                    done_msg = html.Div(
                        "Watershed boundary loaded; basin characteristics unavailable.",
                        className="alert alert-warning",
                        role="alert",
                    )
                else:
                    done_msg = html.Div("Done!", className="alert alert-success", role="alert")
                return [watershed_layer], watershed_table, done_msg

            except Exception as e:
                logger.error(f"Error getting watershed data: {e}")
                error_msg = html.Div("Error getting watershed data", className="alert alert-danger", role="alert")
                return (
                    [],
                    html.P(f"Error getting watershed data: {_web_service_error_text(e)}", className="text-danger"),
                    error_msg,
                )

        return [], html.Div("Click 'Get Watershed Info' to retrieve watershed data."), html.Div("")

    @app.callback(
        [
            Output("marker-layer", "children", allow_duplicate=True),
            Output("stations-layer", "children", allow_duplicate=True),
            Output("watershed-layer", "children", allow_duplicate=True),
            Output("watershed-info-content", "children", allow_duplicate=True),
            Output("status-message", "children", allow_duplicate=True),
            Output("runoff-results", "children", allow_duplicate=True),
            Output("selected-latitude", "value", allow_duplicate=True),
            Output("selected-longitude", "value", allow_duplicate=True),
        ],
        Input("reset-watershed-map-btn", "n_clicks"),
        prevent_initial_call=True,
    )
    def reset_watershed_map_layers(n_clicks):
        """Clear overlays so the user can pick a new drainage point and re-run analysis."""
        if not n_clicks:
            return (
                dash.no_update,
                dash.no_update,
                dash.no_update,
                dash.no_update,
                dash.no_update,
                dash.no_update,
                dash.no_update,
                dash.no_update,
            )
        lat, lon, _ = _project_location_map_center()
        return (
            [],
            [],
            [],
            html.Div(
                "Map cleared. Click the map to select a new drainage point, then use "
                "Obtain nearby streams and Get Watershed Info again.",
                className="text-muted",
            ),
            html.Div(
                "Drainage point and map layers reset to Project Location. Click the map to choose a new point.",
                className="alert alert-info",
                role="alert",
            ),
            f"Map reset to Project Location: {lat:.4f}, {lon:.4f}",
            lat,
            lon,
        )

    # Callback to save impervious outlet option (1A/1B) to data storage
    @app.callback(
        Output("impervious-outlet-option", "value"),
        [Input("impervious-outlet-option", "value"), Input("impervious-outlet-option", "id")],
        prevent_initial_call=False,
    )
    def handle_impervious_outlet_option(value, component_id):
        """Handle impervious outlet option selection and save to data storage."""
        ctx = dash.callback_context

        if not ctx.triggered:
            # Initial load - get saved value or use default, and save it
            outlet_option = dash_storage.get_data("impervious_outlet_option") or "1A"
            dash_storage.set_data("impervious_outlet_option", outlet_option)
            return outlet_option

        # Save to data storage
        dash_storage.set_data("impervious_outlet_option", value)
        return value

    # Callback to save impervious curve number select to data storage
    @app.callback(
        Output("impervious-curve-number-select", "value"),
        [Input("impervious-curve-number-select", "value"), Input("impervious-curve-number-select", "id")],
        prevent_initial_call=False,
    )
    def handle_impervious_curve_number_select(value, component_id):
        """Handle impervious curve number selection and save to data storage."""
        ctx = dash.callback_context

        if not ctx.triggered:
            # Initial load - get saved value or use default, and save it
            impervious_cn = dash_storage.get_data("impervious_curve_number_select")
            dash_storage.set_data("impervious_curve_number_select", impervious_cn)
            return impervious_cn

        # Save to data storage
        dash_storage.set_data("impervious_curve_number_select", value)
        return value

    # Callback to save cover description select to data storage
    @app.callback(
        Output("cover-description-select", "value"),
        [Input("cover-description-select", "value"), Input("cover-description-select", "id")],
        prevent_initial_call=False,
    )
    def handle_cover_description_select(value, component_id):
        """Handle cover description selection and save to data storage."""
        ctx = dash.callback_context

        if not ctx.triggered:
            # Initial load - get saved value or use default, and save it
            cover_desc = dash_storage.get_data("cover_description_select")
            dash_storage.set_data("cover_description_select", cover_desc)
            return cover_desc

        # Save to data storage
        dash_storage.set_data("cover_description_select", value)
        return value

    # Callback to save soil type select to data storage
    @app.callback(
        Output("soil-type-select", "value"),
        [Input("soil-type-select", "value"), Input("soil-type-select", "id")],
        prevent_initial_call=False,
    )
    def handle_soil_type_select(value, component_id):
        """Handle soil type selection and save to data storage."""
        ctx = dash.callback_context

        if not ctx.triggered:
            # Initial load - get saved value or use default, and save it
            soil_type = dash_storage.get_data("soil_type_select")
            dash_storage.set_data("soil_type_select", soil_type)
            return soil_type

        # Save to data storage
        dash_storage.set_data("soil_type_select", value)
        return value

    # Callback for impervious curve number selection
    @app.callback(
        Output("selected-impervious-curve-number-display", "children"),
        Input("impervious-curve-number-select", "value"),
    )
    def update_impervious_curve_number_display(selected_value):
        """Display the selected impervious curve number information."""
        if not selected_value:
            return html.Div("Please select a surface condition.", className="text-muted")

        # Map values to curve numbers
        curve_number_map = {
            "concrete_fresh": {"surface": "Concrete", "condition": "Fresh/Uncracked", "cn": 99},
            "concrete_weathered": {"surface": "Concrete", "condition": "Weathered/Cracked", "cn": 97},
            "asphalt_fresh": {"surface": "Asphalt", "condition": "Fresh/Uncracked", "cn": 99},
            "asphalt_weathered": {"surface": "Asphalt", "condition": "Weathered/Cracked", "cn": 97},
        }

        info = curve_number_map.get(selected_value)
        if info:
            return dbc.Alert(
                [
                    html.H5("Selected Surface Condition", className="mb-2"),
                    html.P(
                        [
                            html.Strong("Surface: "),
                            info["surface"],
                            html.Br(),
                            html.Strong("Condition: "),
                            info["condition"],
                            html.Br(),
                            html.Strong("Curve Number (CN): "),
                            html.Span(str(info["cn"]), className="text-primary fw-bold fs-4"),
                        ],
                        className="mb-0",
                    ),
                ],
                color="info",
            )

        return html.Div("Invalid selection.", className="text-danger")

    # Callback for curve number selection based on cover description and soil type
    @app.callback(
        Output("selected-curve-number-display", "children"),
        [Input("cover-description-select", "value"), Input("soil-type-select", "value")],
    )
    def update_curve_number_display(cover_description, soil_type):
        """Display the selected curve number based on cover description and soil type."""
        if not cover_description or not soil_type:
            return html.Div("Please select both Cover Description and Hydrologic Soil Type.", className="text-muted")

        # Curve number lookup table
        # Structure: {cover_description: {soil_type: curve_number}}
        curve_number_table = {
            "open_space_poor": {"type_a": 56, "type_b": 70, "type_c": 79, "type_d": 84},
            "open_space_fair": {"type_a": 36, "type_b": 57, "type_c": 70, "type_d": 77},
            "open_space_good": {"type_a": 26, "type_b": 48, "type_c": 64, "type_d": 71},
            "natural_desert": {"type_a": 50, "type_b": 67, "type_c": 78, "type_d": 82},
            "developing_urban": {"type_a": 67, "type_b": 79, "type_c": 87, "type_d": 91},
        }

        # Cover description labels
        cover_labels = {
            "open_space_poor": "Open Space - Poor Condition",
            "open_space_fair": "Open Space - Fair Condition",
            "open_space_good": "Open Space - Good Condition",
            "natural_desert": "Natural Desert Landscaping (pervious areas only)",
            "developing_urban": "Developing Urban Areas - Newly Graded Areas",
        }

        # Soil type labels
        soil_labels = {
            "type_a": "Hydrologic Soil Type A",
            "type_b": "Hydrologic Soil Type B",
            "type_c": "Hydrologic Soil Type C",
            "type_d": "Hydrologic Soil Type D",
        }

        # Get curve number
        cn = curve_number_table.get(cover_description, {}).get(soil_type)

        if cn is not None:
            return dbc.Alert(
                [
                    html.H5("Selected Curve Number", className="mb-2"),
                    html.P(
                        [
                            html.Strong("Cover Description: "),
                            cover_labels.get(cover_description, cover_description),
                            html.Br(),
                            html.Strong("Soil Type: "),
                            soil_labels.get(soil_type, soil_type),
                            html.Br(),
                            html.Hr(className="my-2"),
                            html.Strong("Curve Number (CN): "),
                            html.Span(str(cn), className="text-primary fw-bold fs-3"),
                        ],
                        className="mb-0",
                    ),
                ],
                color="info",
            )

        return html.Div("Invalid selection combination.", className="text-danger")

    # Callback for composite CN table based on 1A/1B selection
    @app.callback(
        [
            Output("composite-cn-table", "children"),
            Output("composite-cn-table-store", "data"),
            Output("composite-cn-input-error", "children", allow_duplicate=True),
        ],
        [
            Input("impervious-outlet-option", "value"),
            Input("impervious-curve-number-select", "value"),
            Input("cover-description-select", "value"),
            Input("soil-type-select", "value"),
        ],
        prevent_initial_call="initial_duplicate",
    )
    def update_composite_cn_table(selected_option, impervious_cn_selection, cover_description, soil_type):
        """Update the composite CN table based on 1A or 1B selection."""
        if not selected_option:
            return (
                html.Div("Please select an option (1A or 1B).", className="text-muted"),
                None,
                None,
            )

        # Get CN impervious value from the impervious curve number selection
        cn_impervious_map = {
            "concrete_fresh": 99,
            "concrete_weathered": 97,
            "asphalt_fresh": 99,
            "asphalt_weathered": 97,
        }
        cn_impervious = cn_impervious_map.get(impervious_cn_selection, 50)  # Default to 50 if not selected

        # Get CN pervious value from the cover description and soil type selection
        curve_number_table = {
            "open_space_poor": {"type_a": 56, "type_b": 70, "type_c": 79, "type_d": 84},
            "open_space_fair": {"type_a": 36, "type_b": 57, "type_c": 70, "type_d": 77},
            "open_space_good": {"type_a": 26, "type_b": 48, "type_c": 64, "type_d": 71},
            "natural_desert": {"type_a": 50, "type_b": 67, "type_c": 78, "type_d": 82},
            "developing_urban": {"type_a": 67, "type_b": 79, "type_c": 87, "type_d": 91},
        }
        cn_pervious = curve_number_table.get(cover_description, {}).get(soil_type, 50)  # Default to 50 if not selected

        if selected_option == "1A":
            # Table data for 1A
            table_data = [
                {"Parameter": "CN impervious", "Value": cn_impervious},
                {"Parameter": "CN pervious", "Value": cn_pervious},
                {"Parameter": "Connected Impervious Area %", "Value": 20},
                {"Parameter": "Composite CN", "Value": 50},
            ]
        elif selected_option == "1B":
            # Table data for 1B
            table_data = [
                {"Parameter": "CN impervious", "Value": cn_impervious},
                {"Parameter": "CN pervious", "Value": cn_pervious},
                {"Parameter": "Total Impervious Area %", "Value": 20},
                {"Parameter": "R %", "Value": 1},
                {"Parameter": "Composite CN", "Value": 0},
            ]
        else:
            return (
                html.Div("Invalid option selected.", className="text-danger"),
                None,
                None,
            )

        if table_data:
            # Compute Composite CN based on the formula
            if selected_option == "1A":
                # Formula: ((M11*M13)+(M12*(100-M13)))/100
                # M11: CN impervious, M12: CN pervious, M13: Connected Impervious Area %
                try:
                    m11 = float(table_data[0]["Value"]) if table_data[0]["Value"] != "" else 0
                    m12 = float(table_data[1]["Value"]) if table_data[1]["Value"] != "" else 0
                    m13 = float(table_data[2]["Value"]) if table_data[2]["Value"] != "" else 0
                    composite_cn = ((m11 * m13) + (m12 * (100 - m13))) / 100
                    table_data[3]["Value"] = round(composite_cn, 2)
                except (ValueError, TypeError, IndexError):
                    table_data[3]["Value"] = 0
            elif selected_option == "1B":
                # Formula: (((P11*P13)+(P12*(100-P13)))/100)
                #          -(((P14/100)*P13*((((P11*P13)+(P12*(100-P13)))/100)-P12))/100)
                # P11: CN impervious, P12: CN pervious, P13: Total Impervious Area %, P14: R %
                try:
                    p11 = float(table_data[0]["Value"]) if table_data[0]["Value"] != "" else 0
                    p12 = float(table_data[1]["Value"]) if table_data[1]["Value"] != "" else 0
                    # Use default values of 20 and 1 if empty
                    p13 = float(table_data[2]["Value"]) if table_data[2]["Value"] != "" else 20
                    p14 = float(table_data[3]["Value"]) if table_data[3]["Value"] != "" else 1
                    # First part: ((P11*P13)+(P12*(100-P13)))/100
                    first_part = ((p11 * p13) + (p12 * (100 - p13))) / 100
                    # Second part: ((P14/100)*P13*((((P11*P13)+(P12*(100-P13)))/100)-P12))/100
                    second_part = ((p14 / 100) * p13 * (first_part - p12)) / 100
                    composite_cn = first_part - second_part
                    table_data[4]["Value"] = round(composite_cn, 2)
                except (ValueError, TypeError, IndexError):
                    table_data[4]["Value"] = 0

            table = _composite_cn_excel_table(table_data)
            # Save table data to storage
            dash_storage.set_data("composite_cn_datatable", table_data)
            return table, table_data, None

        return (
            html.Div("No data available for this option.", className="text-warning"),
            None,
            None,
        )

    # Callback to recompute Composite CN when table values are edited
    @app.callback(
        [
            Output("composite-cn-table", "children", allow_duplicate=True),
            Output("composite-cn-table-store", "data", allow_duplicate=True),
            Output("composite-cn-input-error", "children"),
        ],
        [
            Input({"type": "composite-cn-value", "param": ALL}, "value"),
            Input("impervious-outlet-option", "value"),
        ],
        [
            State({"type": "composite-cn-value", "param": ALL}, "id"),
            State("composite-cn-table-store", "data"),
        ],
        prevent_initial_call=True,
    )
    def recompute_composite_cn_from_table(values, selected_option, input_ids, store_data):
        """Recompute Composite CN when any table value is edited."""
        ctx = dash.callback_context
        if not ctx.triggered:
            return dash.no_update, dash.no_update, dash.no_update

        trigger_id = ctx.triggered[0]["prop_id"].split(".")[0]
        # Option changes are handled by update_composite_cn_table; skip here.
        if trigger_id == "impervious-outlet-option":
            return dash.no_update, dash.no_update, None

        if not store_data or not selected_option or not input_ids:
            return dash.no_update, dash.no_update, dash.no_update

        error = _RUNOFF_NEGATIVE_INPUT_ALERT if _param_input_values_have_negative(values) else None
        updated_data = rows_from_param_inputs(values, input_ids, store_data)
        updated_data = _compute_composite_cn_rows(updated_data, selected_option)
        dash_storage.set_data("composite_cn_datatable", updated_data)
        return _composite_cn_excel_table(updated_data), updated_data, error

    # Sync Composite CN into runoff calculations store (Excel table views that store)
    @app.callback(
        Output("runoff-calculations-table", "data"),
        Input("composite-cn-table-store", "data"),
        State("runoff-calculations-table", "data"),
        prevent_initial_call=True,
    )
    def sync_composite_cn_to_runoff_table(cn_store_data, current_table_data):
        """Sync Composite CN value to runoff calculations table."""
        if not cn_store_data:
            return dash.no_update

        composite_cn = None
        for row in cn_store_data:
            if row.get("Parameter") == "Composite CN":
                with contextlib.suppress(ValueError, TypeError):
                    composite_cn = float(row.get("Value", 0))
                break

        if composite_cn is None:
            return dash.no_update

        max_potential_storage = (1000 / composite_cn) - 10 if composite_cn > 0 else 0

        if current_table_data:
            updated_data = [row.copy() for row in current_table_data]
        else:
            updated_data = [
                {"Parameter": "Area (acres)", "Value": 10},
                {"Parameter": "Composite Curve Number", "Value": composite_cn},
                {"Parameter": "24-hour Rainfall (inches)", "Value": 5},
                {"Parameter": "Maximum Potential Storage (inches)", "Value": max_potential_storage},
                {"Parameter": "Initial Abstraction", "Value": 0.05},
                {"Parameter": "Runoff Depth (inches)", "Value": 1},
                {"Parameter": "Runoff/Precipitation Ratio", "Value": 0.2},
                {"Parameter": "Runoff Volume (ft3)", "Value": 10000},
            ]

        for row in updated_data:
            if row.get("Parameter") == "Composite Curve Number":
                row["Value"] = composite_cn
                break

        updated_data = _recompute_runoff_dependent_values(updated_data)
        dash_storage.set_data("runoff_calculations_table", updated_data)
        return updated_data

    @app.callback(
        Output("runoff-calculations-table-view", "children"),
        Input("runoff-calculations-table", "data"),
        prevent_initial_call=False,
    )
    def render_runoff_calculations_table(table_data):
        """Render Excel-like runoff calculations inputs from the store."""
        if not table_data:
            saved = dash_storage.get_data("runoff_calculations_table")
            table_data = saved
        if not table_data:
            return html.Div("No runoff calculation data.", className="text-muted")
        return _runoff_calc_excel_table(table_data)

    @app.callback(
        Output("runoff-calculations-table", "data", allow_duplicate=True),
        Output("runoff-calculations-input-error", "children"),
        Input({"type": "runoff-calc-value", "param": ALL}, "value"),
        State({"type": "runoff-calc-value", "param": ALL}, "id"),
        State("runoff-calculations-table", "data"),
        prevent_initial_call=True,
    )
    def apply_runoff_calc_input_edits(values, input_ids, current_table_data):
        """Commit blur edits from runoff calc inputs and recompute dependents."""
        if not current_table_data or not input_ids:
            return dash.no_update, dash.no_update
        error = _RUNOFF_NEGATIVE_INPUT_ALERT if _param_input_values_have_negative(values) else None
        updated = rows_from_param_inputs(values, input_ids, current_table_data)
        updated = _recompute_runoff_dependent_values(updated)
        if _runoff_rows_equal(updated, current_table_data):
            return dash.no_update, error
        dash_storage.set_data("runoff_calculations_table", updated)
        return updated, error

    # Callback to save runoff single storm latitude to data storage
    @app.callback(
        Output("runoff-single-storm-latitude", "value"),
        [
            Input("runoff-single-storm-latitude", "value"),
            Input("runoff-single-storm-latitude", "n_blur"),
            Input("runoff-single-storm-latitude", "n_submit"),
            Input("runoff-single-storm-latitude", "id"),
        ],
        prevent_initial_call=False,
    )
    def handle_runoff_single_storm_latitude(value, n_blur, n_submit, component_id):
        """Handle runoff single storm latitude input and save to data storage."""
        ctx = dash.callback_context

        if not ctx.triggered:
            # Initial load - get saved value or use default, and save it
            latitude = dash_storage.get_data("runoff_single_storm_latitude")
            if latitude is None:
                latitude = DEFAULT_OVERVIEW_MAP_LAT  # Default value
            else:
                try:
                    latitude = float(latitude)
                except (ValueError, TypeError):
                    latitude = DEFAULT_OVERVIEW_MAP_LAT
            dash_storage.set_data("runoff_single_storm_latitude", latitude)
            return latitude

        # Get the current value from the input
        current_value = value if value is not None else DEFAULT_OVERVIEW_MAP_LAT

        # Determine which trigger caused the callback
        trigger_id = ctx.triggered[0]["prop_id"].split(".")[0]
        trigger_prop = ctx.triggered[0]["prop_id"].split(".")[1]

        # Save latitude for all triggers except initial load
        if trigger_prop != "id":
            try:
                current_value = float(current_value)
                dash_storage.set_data("runoff_single_storm_latitude", current_value)
            except (ValueError, TypeError):
                pass

        return current_value

    # Callback to save runoff single storm longitude to data storage
    @app.callback(
        Output("runoff-single-storm-longitude", "value"),
        [
            Input("runoff-single-storm-longitude", "value"),
            Input("runoff-single-storm-longitude", "n_blur"),
            Input("runoff-single-storm-longitude", "n_submit"),
            Input("runoff-single-storm-longitude", "id"),
        ],
        prevent_initial_call=False,
    )
    def handle_runoff_single_storm_longitude(value, n_blur, n_submit, component_id):
        """Handle runoff single storm longitude input and save to data storage."""
        ctx = dash.callback_context

        if not ctx.triggered:
            # Initial load - get saved value or use default, and save it
            longitude = dash_storage.get_data("runoff_single_storm_longitude")
            if longitude is None:
                longitude = DEFAULT_OVERVIEW_MAP_LON  # Default value
            else:
                try:
                    longitude = float(longitude)
                except (ValueError, TypeError):
                    longitude = DEFAULT_OVERVIEW_MAP_LON
            dash_storage.set_data("runoff_single_storm_longitude", longitude)
            return longitude

        # Get the current value from the input
        current_value = value if value is not None else DEFAULT_OVERVIEW_MAP_LON

        # Determine which trigger caused the callback
        trigger_id = ctx.triggered[0]["prop_id"].split(".")[0]
        trigger_prop = ctx.triggered[0]["prop_id"].split(".")[1]

        # Save longitude for all triggers except initial load
        if trigger_prop != "id":
            try:
                current_value = float(current_value)
                dash_storage.set_data("runoff_single_storm_longitude", current_value)
            except (ValueError, TypeError):
                pass

        return current_value

    @app.callback(
        Output("runoff-single-storm-latitude", "value", allow_duplicate=True),
        Output("runoff-single-storm-longitude", "value", allow_duplicate=True),
        Output("runoff-single-storm-latitude", "readonly"),
        Output("runoff-single-storm-longitude", "readonly"),
        Input("use-site-coordinates-for-runoff-check", "value"),
        prevent_initial_call="initial_duplicate",
    )
    def apply_site_coordinates_to_runoff_latlon(use_site):
        """Fill Step 2 lat/lon from Water Source Source Site when checkbox is checked."""
        use_site = bool(use_site)
        dash_storage.set_data("use_site_coords_for_runoff", use_site)
        if not use_site:
            return dash.no_update, dash.no_update, False, False

        try:
            from mar_dss.app.components.water_source_tab import (
                ensure_water_source_site_coordinates,
            )
        except ImportError:
            from ..components.water_source_tab import (
                ensure_water_source_site_coordinates,
            )

        slat, slon, _, _ = ensure_water_source_site_coordinates()
        dash_storage.set_data("runoff_single_storm_latitude", slat)
        dash_storage.set_data("runoff_single_storm_longitude", slon)
        return float(slat), float(slon), True, True

    _RAIN_STATS_UNAVAILABLE_MSG = (
        "No rain statistics are available, so enter the design storm depth in the Runoff Calculations "
        "table manually."
    )

    def _rain_stats_unavailable_alert(reason=None):
        """Warning shown when no rain statistics could be loaded; reason says why."""
        children = [html.Div(reason, className="mb-1")] if reason else []
        children.append(html.Div(_RAIN_STATS_UNAVAILABLE_MSG))
        return dbc.Alert(children, color="warning", className="mb-0")

    def _rain_stats_coordinate_problem(lat, lon):
        """Return a message if the coordinates can't be a US location, else None."""
        try:
            lat, lon = float(lat), float(lon)
        except (TypeError, ValueError):
            return "Latitude and longitude must be numbers."
        if not -90 <= lat <= 90:
            return f"Latitude {lat:g} is out of range (-90 to 90). Check that latitude and longitude aren't swapped."
        if not -180 <= lon <= 180:
            return f"Longitude {lon:g} is out of range (-180 to 180)."
        if lon > 0 and 15 <= lat <= 72:
            return (
                f"Longitude {lon:g} is east of Greenwich, which is outside the USA. Locations in the USA have a "
                f"negative longitude (west), so try {-lon:g}."
            )
        return None

    def _rain_stats_noaa_reason(message):
        """Explain NOAA's 'no data' message in plain words."""
        if "not within a project area" in (message or "").lower():
            return (
                "NOAA Atlas 14 has no data for this location (NOAA says: \u201c"
                + message
                + "\u201d). Atlas 14 covers most of the USA but not Oregon or Washington, and it does not "
                "cover locations outside the USA. Check the latitude and longitude."
            )
        return f"NOAA returned no data for this location: {message}"

    # Load saved rain events per month on startup (does not commit while typing)
    @app.callback(
        Output("rain-events-per-month", "value"),
        Input("rain-events-per-month", "id"),
        prevent_initial_call=False,
    )
    def load_rain_events_per_month(_component_id):
        """Restore rain events per month from project storage."""
        saved = dash_storage.get_data("rain_events_per_month")
        if saved is None:
            value = 3.0
        else:
            try:
                value = float(saved)
            except (ValueError, TypeError):
                value = 3.0
        if value <= 0:
            value = 3.0
        dash_storage.set_data("rain_events_per_month", value)
        return value

    @app.callback(
        [
            Output("rain-events-per-month", "value", allow_duplicate=True),
            Output("rain-events-per-month", "invalid"),
            Output("rain-events-per-month-feedback", "children"),
        ],
        [
            Input("rain-events-per-month", "n_blur"),
            Input("rain-events-per-month", "n_submit"),
        ],
        State("rain-events-per-month", "value"),
        prevent_initial_call=True,
    )
    def commit_rain_events_per_month(_n_blur, _n_submit, raw_value):
        """Commit rain events on blur/Enter; revert and show error if not a positive number."""
        saved = dash_storage.get_data("rain_events_per_month")
        try:
            last_valid = float(saved) if saved is not None else 3.0
        except (ValueError, TypeError):
            last_valid = 3.0
        if last_valid <= 0:
            last_valid = 3.0

        if raw_value is None or raw_value == "":
            return last_valid, True, "Enter a number."

        try:
            value = float(raw_value)
        except (ValueError, TypeError):
            return last_valid, True, "Enter a valid number."

        if value <= 0:
            return last_valid, True, "Enter a positive number."

        dash_storage.set_data("rain_events_per_month", value)
        return value, False, ""

    # Helper function to create rain statistics table display
    def _create_rain_statistics_display(df_rain):
        """Create the rain statistics table display component."""
        if df_rain is None or df_rain.empty:
            return _rain_stats_unavailable_alert()

        # Create rain statistics table
        rain_statistics_table = dash_table.DataTable(
            data=df_rain.to_dict("records"),
            columns=[{"name": i, "id": i} for i in df_rain.columns],
            style_cell=datatable_base_style_cell(),
            style_header=datatable_base_style_header(),
            style_data=datatable_computed_data_style(),
            page_size=len(df_rain),
            sort_action="native",
            filter_action="native",
            export_format="csv",
        )

        # Return table with heading
        return html.Div(
            [
                html.H6(
                    "Precipitation Frequency Estimates (NOAA Atlas 14) — Precipitation is in inches",
                    className="fw-bold mb-2",
                ),
                html.Small(
                    "Note: The Annual Recurrence Interval (ARI), also known as the return period, is the average "
                    "time interval between rainfall events of a given magnitude or greater. For example: An ARI of "
                    "100 years means that, on average, a precipitation event of that magnitude (e.g., 5.38 inches "
                    "over 24-hr) or greater has a 1% chance (1/100) of being equaled or exceeded in any given year.",
                    className="text-muted d-block mb-2",
                ),
                rain_statistics_table,
                build_table_legend(include_input=False),  # NOAA values are read-only
            ],
        )

    # Callback to load rain statistics table from storage on initial load
    @app.callback(
        Output("rain-statistics-table-placeholder", "children", allow_duplicate=True),
        [
            Input("top-tabs", "active_tab"),
            Input("optional-runoff-tabs", "active_tab"),
        ],
        prevent_initial_call=True,
    )
    def load_rain_statistics_from_storage(top_tab, optional_runoff_tab):
        """Load rain statistics table from storage when tab is accessed."""
        # Only load if we're on the water source tab
        if top_tab != "water-source":
            return dash.no_update

        # Only load when Curve Number nested tab is active (where the table lives)
        if optional_runoff_tab != "curve-number":
            return dash.no_update

        # Get saved rain statistics data
        saved_data = dash_storage.get_data("rain_statistics_table")
        if saved_data:
            try:
                # Convert saved data back to DataFrame
                df_rain = pd.DataFrame(saved_data)
                return _create_rain_statistics_display(df_rain)
            except Exception as e:
                logger.warning(f"Error loading rain statistics from storage: {e}")
                return dash.no_update

        return dash.no_update

    # Callback for "Download Rain Statistics" button in Runoff for Single Storm card
    @app.callback(
        Output("rain-statistics-table-placeholder", "children", allow_duplicate=True),
        Output("rain-statistics-download-message", "children"),
        Input("download-rain-statistics-btn", "n_clicks"),
        [State("runoff-single-storm-latitude", "value"), State("runoff-single-storm-longitude", "value")],
        prevent_initial_call=True,
    )
    def download_rain_statistics(n_clicks, lat, lon):
        """Download rain statistics and display as table side by side with runoff calculations table."""
        if n_clicks and n_clicks > 0 and (lat is None or lon is None):
            return html.Div(), dbc.Alert(
                "Enter the latitude and longitude, then click Download Rain Statistics.",
                color="warning",
                className="mb-0",
            )
        if n_clicks and n_clicks > 0 and lat is not None and lon is not None:
            problem = _rain_stats_coordinate_problem(lat, lon)
            if problem:
                return html.Div(), _rain_stats_unavailable_alert(problem)
            try:
                # Get rain data
                df_rain = get_rain_data(lat, lon)

                if df_rain is None or df_rain.empty:
                    return html.Div(), _rain_stats_unavailable_alert(
                        "NOAA's reply didn't contain a rain statistics table."
                    )

                # Save to data storage
                rain_data_dict = df_rain.to_dict("records")
                dash_storage.set_data("rain_statistics_table", rain_data_dict)

                # Create and return display
                return _create_rain_statistics_display(df_rain), html.Div()

            except RainStatisticsError as e:
                logger.info(f"No NOAA Atlas 14 data for {lat}, {lon}: {e}")
                return html.Div(), _rain_stats_unavailable_alert(_rain_stats_noaa_reason(str(e)))
            except requests.exceptions.RequestException as e:
                logger.error(f"Could not reach NOAA for rain statistics: {e}")
                return html.Div(), _rain_stats_unavailable_alert(
                    "Couldn't reach the NOAA rain statistics service. Check the internet connection and try "
                    "again; the NOAA site is sometimes busy or down."
                )
            except Exception as e:
                logger.exception(f"Error downloading rain statistics: {e}")
                return html.Div(), _rain_stats_unavailable_alert(f"Error downloading rain statistics: {e}")

        return dash.no_update, dash.no_update

    # Helper function to create monthly runoff display
    def _create_monthly_runoff_display(monthly_rain):
        """Create the monthly runoff table and chart display component."""
        if monthly_rain is None or monthly_rain.empty:
            return html.P("No monthly rain data available", className="text-warning")

        # Prefer ft3/month label; migrate older saved column name for display
        if "Runoff Volume (ft3)" in monthly_rain.columns and "Runoff Volume (ft3/month)" not in monthly_rain.columns:
            monthly_rain = monthly_rain.rename(columns={"Runoff Volume (ft3)": "Runoff Volume (ft3/month)"})

        # Column styling: Month = label; all value columns = calculated (blue)
        monthly_columns = list(monthly_rain.columns)
        label_cols = [c for c in monthly_columns if c == "Month"]
        computed_cols = [c for c in monthly_columns if c != "Month"]

        monthly_rain_table = dash_table.DataTable(
            data=monthly_rain.to_dict("records"),
            columns=[{"name": i, "id": i} for i in monthly_columns],
            style_cell=datatable_base_style_cell(textAlign="left"),
            style_header=datatable_base_style_header(),
            style_data=datatable_computed_data_style(),
            style_data_conditional=datatable_column_styles(
                label_columns=label_cols,
                computed_columns=computed_cols,
            ),
            page_size=len(monthly_rain),
            sort_action="native",
            filter_action="native",
            export_format="csv",
        )

        # Create grouped bar chart for monthly rain and runoff depth
        fig = go.Figure(
            data=[
                go.Bar(
                    name="Rainfall",
                    x=monthly_rain["Month"],
                    y=monthly_rain["Rain (inches)"],
                    marker_color="steelblue",
                    text=monthly_rain["Rain (inches)"].round(2),
                    textposition="outside",
                ),
                go.Bar(
                    name="Runoff depth (inches)",
                    x=monthly_rain["Month"],
                    y=monthly_rain["Runoff depth (inches)"],
                    marker_color="orange",
                    text=monthly_rain["Runoff depth (inches)"].round(2),
                    textposition="outside",
                ),
            ],
        )

        fig.update_layout(
            title="Monthly Average Precipitation and Runoff Depth",
            xaxis_title="Month",
            yaxis_title="Depth (inches)",
            xaxis={"tickangle": -45},
            barmode="group",  # Group bars side by side
            height=450,
            # Bottom margin holds the month labels, the axis title and the legend.
            margin={"l": 50, "r": 30, "t": 50, "b": 150},
            # Legend centred along the bottom edge of the figure, below the axis title,
            # so it doesn't overlap the chart title or the month labels.
            legend={
                "orientation": "h",
                "yref": "container",
                "yanchor": "bottom",
                "y": 0.01,
                "xanchor": "center",
                "x": 0.5,
            },
        )
        # Keep the value labels above the tallest bars from being cut off at the top.
        fig.update_traces(cliponaxis=False)
        monthly_rain_chart = dcc.Graph(figure=fig)

        # Return table and chart side by side
        return html.Div(
            [
                dbc.Row(
                    [
                        dbc.Col([monthly_rain_table], width=6),
                        dbc.Col([monthly_rain_chart], width=6),
                    ],
                ),
                build_table_legend(include_input=False),  # every value here is calculated
            ],
        )

    # Callback to load monthly runoff data from storage on initial load
    @app.callback(
        Output("monthly-runoff-estimation-content", "children", allow_duplicate=True),
        [
            Input("top-tabs", "active_tab"),
            Input("optional-runoff-tabs", "active_tab"),
        ],
        prevent_initial_call=True,
    )
    def load_monthly_runoff_from_storage(top_tab, optional_runoff_tab):
        """Load monthly runoff table from storage when tab is accessed."""
        # Only load if we're on the water source tab
        if top_tab != "water-source":
            return dash.no_update

        # Only load when Curve Number nested tab is active (where the table lives)
        if optional_runoff_tab != "curve-number":
            return dash.no_update

        # Get saved monthly runoff data
        saved_data = dash_storage.get_data("monthly_runoff_table")
        if saved_data:
            try:
                # Convert saved data back to DataFrame
                monthly_rain = pd.DataFrame(saved_data)
                return _create_monthly_runoff_display(monthly_rain)
            except Exception as e:
                logger.warning(f"Error loading monthly runoff from storage: {e}")
                return dash.no_update

        return dash.no_update

    # Callback for "Get Monthly Rainfall and Runoff" button in Monthly Runoff Estimation card
    @app.callback(
        [
            Output("monthly-runoff-estimation-content", "children", allow_duplicate=True),
            Output("flow-data-store", "data", allow_duplicate=True),
        ],
        Input("get-monthly-rain-btn", "n_clicks"),
        # Checking Use Runoff For Recharge runs the same calculation, so the monthly
        # volumes are filled in even if Get Monthly Rainfall and Runoff wasn't clicked.
        Input("use-runoff-for-recharge-check", "value"),
        # Changing the curve number, area or rain events recalculates the monthly runoff
        # from the rainfall already downloaded (no new download).
        Input("runoff-calculations-table", "data"),
        Input("rain-events-per-month", "value"),
        [
            State("runoff-single-storm-latitude", "value"),
            State("runoff-single-storm-longitude", "value"),
        ],
        prevent_initial_call=True,
    )
    def get_monthly_rain_for_runoff(
        n_clicks,
        use_runoff_for_recharge,
        runoff_table_data,
        rain_events_per_month,
        lat,
        lon,
    ):
        """Get monthly rain data and display as table and chart side by side."""
        trigger = dash.callback_context.triggered_id
        if trigger in ("runoff-calculations-table", "rain-events-per-month"):
            saved = dash_storage.get_data("monthly_runoff_table")
            if not saved:
                return dash.no_update, dash.no_update  # nothing downloaded yet
            try:
                saved_df = pd.DataFrame(saved)
                if "Rain (inches)" not in saved_df.columns:
                    return dash.no_update, dash.no_update
                monthly_rain = _monthly_runoff_from_rain(
                    saved_df.drop(
                        columns=["Runoff depth (inches)", "Runoff Volume (ft3/month)", "Runoff Volume (ft3)"],
                        errors="ignore",
                    ),
                    runoff_table_data,
                    rain_events_per_month,
                )
            except Exception as e:
                logger.error(f"Error recalculating monthly runoff: {e}")
                return dash.no_update, dash.no_update
            dash_storage.set_data("monthly_runoff_table", monthly_rain.to_dict("records"))
            flow_store_update = dash.no_update
            if use_runoff_for_recharge:
                flow_store_update = _sync_runoff_volumes_to_monthly_flow() or dash.no_update
            return _create_monthly_runoff_display(monthly_rain), flow_store_update
        if trigger == "use-runoff-for-recharge-check":
            if not use_runoff_for_recharge:
                return dash.no_update, dash.no_update  # unchecking leaves the values as they are
        elif not (n_clicks and n_clicks > 0):
            return dash.no_update, dash.no_update
        if lat is None or lon is None:
            return (
                html.P(
                    "Enter the latitude and longitude above to get monthly rainfall and runoff.",
                    className="text-warning",
                ),
                dash.no_update,
            )
        try:
            # Get monthly rain data
            monthly_rain = get_monthly_rain(lat, lon)
            if monthly_rain is None or monthly_rain.empty:
                return html.P("No monthly rain data available", className="text-warning"), dash.no_update
            monthly_rain = _monthly_runoff_from_rain(monthly_rain, runoff_table_data, rain_events_per_month)

            # Save to data storage
            monthly_rain_dict = monthly_rain.to_dict("records")
            dash_storage.set_data("monthly_runoff_table", monthly_rain_dict)

            flow_store_update = dash.no_update
            if use_runoff_for_recharge:
                flow_data = _sync_runoff_volumes_to_monthly_flow()
                if flow_data:
                    flow_store_update = flow_data

            return _create_monthly_runoff_display(monthly_rain), flow_store_update

        except Exception as e:
            logger.error(f"Error getting monthly rain data: {e}")
            return html.P(f"Error getting monthly rain data: {str(e)}", className="text-danger"), dash.no_update

