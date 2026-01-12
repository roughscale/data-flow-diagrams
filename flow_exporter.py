import argparse
import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from neo4j import GraphDatabase, Driver, Session

from . import drawio_exporter


CLASSIFICATION_COLOR_MAP: Dict[str, Dict[str, str]] = {
    "full_pan_sad": {"color": "#e74c3c", "label": "Full PAN/SAD"},
    "encrypted_pan_sad": {"color": "#27ae60", "label": "Encrypted PAN/SAD"},
    "encrypted_chd": {"color": "#27ae60", "label": "Encrypted PAN/SAD"},
    "tokenized_pan": {"color": "#8e44ad", "label": "Tokenized PAN"},
    "masked_pan": {"color": "#e67e22", "label": "Masked PAN"},
}
LEGEND_ORDER = ["full_pan_sad", "encrypted_pan_sad", "tokenized_pan", "masked_pan"]


def _coalesce_level_clause(alias: str) -> str:
    """Helper used to reuse the level filter logic between queries."""
    return (
        f"coalesce({alias}.level_min, 0) <= $level "
        f"AND $level <= coalesce({alias}.level_max, 99)"
    )


def fetch_nodes(session: Session, flow_id: str, level: int) -> List[Dict[str, Any]]:
    query = f"""
    MATCH (f:Flow {{flow_id: $flow_id}})-[rel:USES]->(p:Participant)
    WHERE {_coalesce_level_clause('rel')}
    OPTIONAL MATCH (g:AbstractionGroup)-[:GROUPS]->(p)
    WITH p, labels(p) AS lbls, rel.role AS role, collect(g)[0] AS grp
    RETURN p AS participant,
           lbls AS labels,
           role AS role,
           grp.group_id AS group_id,
           grp.name AS group_name,
           grp.level AS group_level
    ORDER BY participant.name
    """
    nodes: List[Dict[str, Any]] = []
    for record in session.run(query, flow_id=flow_id, level=level):
        participant = record["participant"]
        labels = [label for label in record["labels"] if label != "Participant"]
        node_payload = {
            "id": participant["participant_id"],
            "name": participant.get("name"),
            "layer": participant.get("layer"),
            "system": participant.get("system"),
            "pci_role": participant.get("pci_role"),
            "level": participant.get("level"),
            "role": record.get("role"),
            "labels": labels,
        }
        if record.get("group_id"):
            node_payload["group"] = {
                "id": record["group_id"],
                "name": record["group_name"],
                "level": record["group_level"],
            }
        nodes.append(node_payload)
    return nodes


def fetch_call_edges(session: Session, flow_id: str, level: int) -> List[Dict[str, Any]]:
    query = f"""
    MATCH (src:Participant)-[rel:CALLS {{flow_id: $flow_id}}]->(dst:Participant)
    WHERE {_coalesce_level_clause('rel')}
    OPTIONAL MATCH (msg:Message {{message_id: rel.message_id}})
    RETURN src.participant_id AS source_id,
           dst.participant_id AS target_id,
           rel.sequence_order AS sequence_order,
           rel.transport AS transport,
           rel.notes AS notes,
           rel.synchronous AS synchronous,
           rel.message_id AS message_id,
           msg.payload_summary AS payload_summary,
           msg.data_classification AS data_classification
    ORDER BY rel.sequence_order
    """
    edges: List[Dict[str, Any]] = []
    for record in session.run(query, flow_id=flow_id, level=level):
        label = record.get("payload_summary") or record.get("message_id") or ""
        edges.append(
            {
                "type": "CALLS",
                "from": record["source_id"],
                "to": record["target_id"],
                "sequence": record.get("sequence_order"),
                "label": label,
                "transport": record.get("transport"),
                "notes": record.get("notes"),
                "data_classification": record.get("data_classification"),
                "synchronous": record.get("synchronous"),
            }
        )
    return edges


def fetch_persistence_edges(session: Session, flow_id: str, level: int) -> List[Dict[str, Any]]:
    query = f"""
    MATCH (src:Participant)-[rel:PERSISTS {{flow_id: $flow_id}}]->(store:Participant)
    WHERE {_coalesce_level_clause('rel')}
    RETURN src.participant_id AS source_id,
           store.participant_id AS target_id,
           rel.operation AS operation
    ORDER BY source_id
    """
    edges: List[Dict[str, Any]] = []
    for record in session.run(query, flow_id=flow_id, level=level):
        edges.append(
            {
                "type": "PERSISTS",
                "from": record["source_id"],
                "to": record["target_id"],
                "label": f"{record.get('operation', 'write').upper()}",
            }
        )
    return edges


def fetch_steps(session: Session, flow_id: str, level: int) -> List[Dict[str, Any]]:
    query = """
    MATCH (f:Flow {flow_id: $flow_id})-[rel:HAS_STEP]->(msg:Message)
    WHERE coalesce(rel.level, 0) <= $level
    OPTIONAL MATCH (msg)-[:DESCRIBES]->(data:DataElement)
    WITH msg, rel, collect(
        CASE
            WHEN data IS NULL THEN null
            ELSE {
                id: data.data_element_id,
                name: data.name,
                classification: data.data_classification
            }
        END
    ) AS data_points
    RETURN msg.message_id AS message_id,
           msg.payload_summary AS payload_summary,
           msg.data_classification AS data_classification,
           rel.name AS step_name,
           rel.level AS level,
           data_points
    ORDER BY rel.level
    """
    steps: List[Dict[str, Any]] = []
    for record in session.run(query, flow_id=flow_id, level=level):
        data_points = [item for item in record["data_points"] if item]
        steps.append(
            {
                "message_id": record["message_id"],
                "name": record.get("step_name"),
                "level": record.get("level"),
                "payload_summary": record.get("payload_summary"),
                "data_classification": record.get("data_classification"),
                "data_elements": data_points,
            }
        )
    return steps


def build_mermaid_payload(driver: Driver, flow_id: str, level: int, direction: str = "LR") -> Dict[str, Any]:
    with driver.session() as session:
        nodes = fetch_nodes(session, flow_id, level)
        edges = []
        edges.extend(fetch_call_edges(session, flow_id, level))
        edges.extend(fetch_persistence_edges(session, flow_id, level))
        steps = fetch_steps(session, flow_id, level)
    payload = {
        "flow_id": flow_id,
        "level": level,
        "direction": direction,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "nodes": nodes,
        "edges": edges,
        "steps": steps,
    }
    return payload


def _classification_color(classification: Optional[str]) -> Optional[str]:
    if not classification:
        return None
    key = classification.lower()
    return CLASSIFICATION_COLOR_MAP.get(key, {}).get("color")


def _collapse_nodes_by_group(
    nodes: List[Dict[str, Any]], level: Optional[int]
) -> tuple[List[Dict[str, Any]], Dict[str, str]]:
    """Collapse participants into abstraction groups when requested level hides detail."""
    if not nodes:
        return nodes, {}

    collapse_map: Dict[str, str] = {}
    grouped: Dict[str, Dict[str, Any]] = {}
    visible: List[Dict[str, Any]] = []

    for node in nodes:
        group_meta = node.get("group")
        group_level = group_meta.get("level") if group_meta else None
        if (
            group_meta
            and group_meta.get("id")
            and group_level is not None
            and level is not None
            and level <= group_level
        ):
            group_id = group_meta["id"]
            entry = grouped.setdefault(
                group_id,
                {
                    "name": group_meta.get("name") or group_id,
                    "level": group_level,
                    "members": [],
                },
            )
            entry["members"].append(node)
            collapse_map[node["id"]] = group_id
        else:
            visible.append(node)

    for group_id, entry in grouped.items():
        members = entry["members"]
        first = members[0]
        roles = sorted(
            {member.get("role") for member in members if member.get("role")}
        )
        aggregated = {
            "id": group_id,
            "name": entry["name"],
            "layer": first.get("layer"),
            "system": first.get("system"),
            "pci_role": first.get("pci_role"),
            "role": ", ".join(roles) if roles else None,
            "labels": ["GroupedParticipant"],
            "collapsed_members": [member["id"] for member in members],
        }
        visible.append(aggregated)

    return visible, collapse_map


def _is_response_label(label: Optional[str]) -> bool:
    if not label:
        return False
    lowered = label.lower()
    response_keywords = [
        " response",
        "respond",
        "return",
        "returns",
        "passes response",
    ]
    return any(keyword in lowered for keyword in response_keywords)


def _column_order_for_node(node: Dict[str, Any]) -> int:
    layer = (node.get("layer") or "").lower()
    if "client" in layer:
        return 0
    if "gateway" in layer or "controller" in layer:
        return 1
    if "domain" in layer or "service" in layer:
        return 1
    if "data store" in layer or "datastore" in layer:
        return 1
    if "external" in layer:
        return 2
    return 1

def _to_graph_mermaid(payload: Dict[str, Any]) -> str:
    direction = payload.get("direction", "LR")
    buffer: List[str] = [f"graph {direction}"]
    edge_styles: List[str] = []
    edge_index = 0
    alias_map: Dict[str, str] = {}
    nodes_raw = payload.get("nodes", [])
    nodes_collapsed, collapse_map = _collapse_nodes_by_group(nodes_raw, payload.get("level"))
    nodes = sorted(nodes_collapsed, key=_participant_sort_key)

    def append_edge(line: str, color: Optional[str]) -> None:
        nonlocal edge_index
        buffer.append(line)
        if color:
            edge_styles.append(f"  linkStyle {edge_index} stroke:{color},color:{color}")
        edge_index += 1

    # Emit node declarations.
    for node in nodes:
        node_id = node["id"]
        alias = _sanitize_identifier(node_id)
        suffix = 1
        base_alias = alias
        while alias in alias_map.values():
            suffix += 1
            alias = f"{base_alias}_{suffix}"
        alias_map[node_id] = alias
        label = node.get("name") or node_id
        role = node.get("role") or ""
        extra = f" ({role})" if role else ""
        buffer.append(f'  {alias}["{label}{extra}"]')

    # Emit edges, filtering for CHD/SAD-carrying flows only.
    chd_classes = {
        "full_pan_sad",
        "encrypted_pan_sad",
        "encrypted_chd",
        "tokenized_pan",
        "masked_pan",
        "chd_sad",
    }
    for edge in payload.get("edges", []):
        classification = edge.get("data_classification")
        classification_key = classification.lower() if classification else None
        if classification_key not in chd_classes:
            continue
        mapped_source = collapse_map.get(edge["from"], edge["from"])
        mapped_target = collapse_map.get(edge["to"], edge["to"])
        source = alias_map.get(mapped_source)
        target = alias_map.get(mapped_target)
        if not source or not target:
            continue
        if source == target:
            continue
        label = edge.get("label") or edge.get("type", "")
        color = _classification_color(classification)
        if edge["type"] == "PERSISTS":
            append_edge(f"  {source} -. {label} .-> {target}", color)
        else:
            append_edge(f"  {source} -- {label} --> {target}", color)

    # Add subgraphs to keep data stores vertically aligned with their source.
    stack_pairs: List[tuple[str, str]] = []
    for edge in payload.get("edges", []):
        target_id = collapse_map.get(edge["to"], edge["to"])
        source_id = collapse_map.get(edge["from"], edge["from"])
        source_alias = alias_map.get(source_id)
        target_alias = alias_map.get(target_id)
        if not source_alias or not target_alias or source_alias == target_alias:
            continue
        target_node = next((node for node in nodes if node["id"] == target_id), None)
        if not target_node:
            continue
        if edge.get("type") != "PERSISTS" and not (
            "DataStore" in target_node.get("labels", [])
            or (target_node.get("layer") or "").lower() == "data store"
        ):
            continue
        stack_pairs.append((source_alias, target_alias))

    # Optional steps as comments.
    for step in payload.get("steps", []):
        comment = step.get("name") or step.get("message_id")
        buffer.append(f"  %% Step: {comment}")

    for source_alias, target_alias in stack_pairs:
        buffer.append(f"  subgraph stack_{source_alias}_{target_alias}")
        buffer.append("    direction TB")
        buffer.append(f"    {source_alias}")
        buffer.append(f"    {target_alias}")
        buffer.append("  end")

    buffer.append("  subgraph Legend")
    for key in LEGEND_ORDER:
        config = CLASSIFICATION_COLOR_MAP.get(key)
        if not config:
            continue
        color = config["color"]
        label = config["label"]
        src = f"{key.replace('_', '')}LegendSrc"
        dst = f"{key.replace('_', '')}LegendDst"
        append_edge(f'    {src}([" "]) -->|{label}| {dst}([" "])', color)
    buffer.append("  end")

    buffer.extend(edge_styles)
    return "\n".join(buffer)


def _sanitize_identifier(value: str) -> str:
    cleaned = "".join(ch if ch.isalnum() else "_" for ch in value or "")
    if not cleaned:
        cleaned = "participant"
    if cleaned[0].isdigit():
        cleaned = f"p_{cleaned}"
    return cleaned


LAYER_ORDER = {
    "client": 0,
    "External Client": 0,
    "gateway controller": 1,
    "Gateway Controller": 1,
    "framework": 1,
    "domain service": 2,
    "Domain Service": 2,
    "service": 2,
    "data store": 3,
    "Data Store": 3,
    "cache": 3,
    "external service": 4,
    "External Service": 4,
    "queue": 5,
    None: 99,
}


def _participant_sort_key(node: Dict[str, Any]) -> tuple:
    layer = node.get("layer")
    order = LAYER_ORDER.get(layer, LAYER_ORDER.get(layer.lower(), 99) if layer else 99)
    return (order, node.get("name") or node.get("id"))


def _to_sequence_mermaid(payload: Dict[str, Any]) -> str:
    buffer: List[str] = ["sequenceDiagram"]
    nodes_raw = payload.get("nodes", [])
    nodes_collapsed, collapse_map = _collapse_nodes_by_group(nodes_raw, payload.get("level"))
    nodes = sorted(nodes_collapsed, key=_participant_sort_key)
    edges_raw = [edge for edge in payload.get("edges", []) if edge.get("type") == "CALLS"]
    edges: List[Dict[str, Any]] = []
    for edge in edges_raw:
        mapped_source = collapse_map.get(edge["from"], edge["from"])
        mapped_target = collapse_map.get(edge["to"], edge["to"])
        if mapped_source == mapped_target:
            continue
        adjusted = dict(edge)
        adjusted["from"] = mapped_source
        adjusted["to"] = mapped_target
        edges.append(adjusted)

    alias_map: Dict[str, str] = {}
    for node in nodes:
        node_id = node["id"]
        alias = _sanitize_identifier(node_id)
        # Ensure uniqueness if two ids sanitise to the same alias
        suffix = 1
        base_alias = alias
        while alias in alias_map.values():
            suffix += 1
            alias = f"{base_alias}_{suffix}"
        alias_map[node_id] = alias
        label = node.get("name") or node_id
        role = node.get("role")
        role_suffix = f" ({role})" if role else ""
        buffer.append(f'  participant {alias} as {label}{role_suffix}')

    for edge in sorted(edges, key=lambda e: (e.get("sequence") or 0)):
        source_alias = alias_map.get(edge["from"])
        target_alias = alias_map.get(edge["to"])
        if not source_alias or not target_alias:
            continue
        label = edge.get("label") or edge.get("message_id") or ""
        synchronous = edge.get("synchronous")
        arrow = "->>" if synchronous or synchronous is None else "-->"
        response_arrow = "-->>" if synchronous or synchronous is None else "-->"
        dotted_arrow = "..>>" if synchronous or synchronous is None else "..>"
        if _is_response_label(label):
            arrow = response_arrow
        if not label:
            arrow = dotted_arrow
        buffer.append(f"  {source_alias} {arrow} {target_alias}: {label}")

    for step in payload.get("steps", []):
        comment = step.get("name") or step.get("message_id")
        buffer.append(f"  %% Step: {comment}")

    return "\n".join(buffer)


def _to_drawio(payload: Dict[str, Any]) -> str:
    nodes_raw = payload.get("nodes", [])
    nodes_collapsed, collapse_map = _collapse_nodes_by_group(
        nodes_raw, payload.get("level")
    )
    nodes = sorted(nodes_collapsed, key=_participant_sort_key)
    return drawio_exporter.build_drawio_diagram(
        payload=payload,
        nodes=nodes,
        collapse_map=collapse_map,
        classification_map=CLASSIFICATION_COLOR_MAP,
        layer_order=LAYER_ORDER,
    )



def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Export a flow slice from Neo4j into a Mermaid-ready JSON structure."
    )
    parser.add_argument("--flow-id", required=True, help="Flow identifier (e.g. FZ-REFUND)")
    parser.add_argument("--level", type=int, default=0, help="Abstraction level (0=L0, 1=L1, etc.)")
    parser.add_argument(
        "--direction",
        choices=("LR", "RL", "TB", "BT"),
        default="LR",
        help="Mermaid graph direction (defaults to LR).",
    )
    parser.add_argument("--uri", default=os.getenv("NEO4J_URI", "bolt://localhost:7687"))
    parser.add_argument("--user", default=os.getenv("NEO4J_USER", "neo4j"))
    parser.add_argument("--password", default=os.getenv("NEO4J_PASSWORD", "neo4jPass"))
    parser.add_argument(
        "--diagram",
        choices=("graph", "sequence"),
        default="graph",
        help="When format=mermaid, choose between graph or sequence diagram output.",
    )
    parser.add_argument(
        "--format",
        choices=("json", "mermaid", "drawio"),
        default="json",
        help="Output format (raw json or mermaid syntax).",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    driver = GraphDatabase.driver(args.uri, auth=(args.user, args.password))
    try:
        payload = build_mermaid_payload(driver, args.flow_id, args.level, args.direction)
        if args.format == "json":
            print(json.dumps(payload, indent=2))
        elif args.format == "mermaid":
            if args.diagram == "sequence":
                print(_to_sequence_mermaid(payload))
            else:
                print(_to_graph_mermaid(payload))
        else:
            print(_to_drawio(payload))
    finally:
        driver.close()


if __name__ == "__main__":
    main()
