# hard constraints for mar options

import mar_dss.app.utils.data_storage as data_storage
from mar_dss.mar.options import MAROption


def hard_constraints(option: MAROption) -> list[dict[str, bool]]:
    """Generate hard constraints for MAR options."""

    constraints = []
    graph = data_storage.get_data("decision_graph")

    if graph.get_node_value("confined"):
        aquifer_type = "confined"
    else:
        aquifer_type = "unconfined"
    # graph.get_node_value('aq_type')  # ['Unconfined', 'Confined', 'Semi-confined', 'Karstic', 'Fractured', 'Other']

    # ==================================================================
    # Surface rechargeability
    # ==================================================================
    if aquifer_type.lower() == "Unconfined".lower():
        check = True
        why = "Unconfined aquifer is suitable for surface recharge"
    else:
        if option.name in ["Surface Recharge"]:
            check = False
            why = f"Surface recharge is not suitable for recharging {aquifer_type} aquifer"
        else:
            check = True
            why = f"{option.name} is suitable for recharging {aquifer_type} aquifer"
    initial_surface_rechargeability = {
        "name": "Physical surface rechargeability",
        "pass": check,
        "why": why,
        "type": "hydrogeologic",
    }
    constraints.append(initial_surface_rechargeability)

    # Vadose zone contamination, target aquifer anthropogenic contamination, and
    # Recharge Efficiency are soft constraints (Warning) in soft_constraints.py.

    return constraints
