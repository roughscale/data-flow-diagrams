from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Tuple
import xml.etree.ElementTree as ET


DRAWIO_BASE_STYLE = (
    "shape=rectangle;rounded=1;whiteSpace=wrap;html=1;strokeColor=#1f2a44;"
    "fillColor=#dee6f3;fontSize=16;fontColor=#111827;align=left;spacing=12;"
    "verticalAlign=middle;spacingLeft=18;spacingRight=18;"
)
DRAWIO_CHD_STYLE = DRAWIO_BASE_STYLE + "fillColor=#fde5dd;"
DRAWIO_PAGE_MARGIN_X = 140
DRAWIO_PAGE_MARGIN_Y = 110
DRAWIO_COLUMN_WIDTH = 360
DRAWIO_ROW_HEIGHT = 260
DRAWIO_NODE_WIDTH = 240
DRAWIO_NODE_HEIGHT = 110
DRAWIO_STUB_LENGTH = 120
DRAWIO_PAGE_MIN_WIDTH = 1800
DRAWIO_PAGE_MIN_HEIGHT = 1200


@dataclass(frozen=True)
class NodePosition:
    column: int
    row: int
    x: float
    y: float


def build_drawio_diagram(
    payload: Dict[str, Any],
    nodes: List[Dict[str, Any]],
    collapse_map: Dict[str, str],
    classification_map: Dict[str, Dict[str, str]],
    layer_order: Dict[str, int],
) -> str:
    edges = _map_edges(payload.get("edges", []), collapse_map)
    positions, page_width, page_height = _layout_nodes(nodes, edges, layer_order)
    graph_model, root = _init_graph_root(page_width, page_height)
    cell_lookup = _build_nodes(nodes, positions, graph_model, root)
    _build_edges(edges, cell_lookup, classification_map)
    return _wrap_cells(payload.get("flow_id", "Flow"), graph_model)


def _map_edges(
    edges: Iterable[Dict[str, Any]], collapse_map: Dict[str, str]
) -> List[Dict[str, Any]]:
    mapped: List[Dict[str, Any]] = []
    for edge in edges:
        source_id = collapse_map.get(edge.get("from"), edge.get("from"))
        target_id = collapse_map.get(edge.get("to"), edge.get("to"))
        if not source_id or not target_id or source_id == target_id:
            continue
        mapped.append({**edge, "from": source_id, "to": target_id})
    return mapped


def _layout_nodes(
    nodes: List[Dict[str, Any]],
    edges: List[Dict[str, Any]],
    layer_order: Dict[str, int],
) -> Tuple[Dict[str, NodePosition], int, int]:
    node_lookup = {node["id"]: node for node in nodes}
    parent_map: Dict[str, str] = {}
    for edge in edges:
        target = node_lookup.get(edge["to"])
        if not target:
            continue
        if _is_datastore(target):
            parent_map.setdefault(edge["to"], edge["from"])

    column_cache: Dict[str, int] = {}

    def resolve_column(node_id: str) -> int:
        if node_id in column_cache:
            return column_cache[node_id]
        node = node_lookup.get(node_id, {})
        layer = node.get("layer")
        order = layer_order.get(layer)
        if order is None and layer:
            order = layer_order.get(layer.lower())
        if order is None:
            order = 2
        if node_id in parent_map:
            order = resolve_column(parent_map[node_id])
        column_cache[node_id] = order
        return order

    for node in nodes:
        resolve_column(node["id"])

    column_slots: Dict[int, int] = defaultdict(int)
    positions: Dict[str, NodePosition] = {}

    def assign(node_id: str) -> NodePosition:
        if node_id in positions:
            return positions[node_id]
        column = column_cache.get(node_id, 1)
        if node_id in parent_map:
            parent_pos = assign(parent_map[node_id])
            row = parent_pos.row + 1
        else:
            row = column_slots[column]
            column_slots[column] = row + 2
        x = DRAWIO_PAGE_MARGIN_X + column * DRAWIO_COLUMN_WIDTH
        y = DRAWIO_PAGE_MARGIN_Y + row * DRAWIO_ROW_HEIGHT
        pos = NodePosition(column=column, row=row, x=x, y=y)
        positions[node_id] = pos
        return pos

    for node in nodes:
        assign(node["id"])

    max_column = max((pos.column for pos in positions.values()), default=3)
    max_row = max((pos.row for pos in positions.values()), default=2)
    page_width = max(
        DRAWIO_PAGE_MIN_WIDTH,
        DRAWIO_PAGE_MARGIN_X * 2 + (max_column + 2) * DRAWIO_COLUMN_WIDTH,
    )
    page_height = max(
        DRAWIO_PAGE_MIN_HEIGHT,
        DRAWIO_PAGE_MARGIN_Y * 2 + (max_row + 2) * DRAWIO_ROW_HEIGHT,
    )
    return positions, page_width, page_height


def _init_graph_root(page_width: int, page_height: int) -> Tuple[ET.Element, ET.Element]:
    graph_model = ET.Element(
        "mxGraphModel",
        attrib={
            "dx": "0",
            "dy": "0",
            "grid": "1",
            "gridSize": "10",
            "page": "1",
            "pageScale": "1",
            "pageWidth": str(page_width),
            "pageHeight": str(page_height),
            "background": "#f8fafc",
            "math": "0",
        },
    )
    root = ET.SubElement(graph_model, "root")
    ET.SubElement(root, "mxCell", id="0")
    ET.SubElement(root, "mxCell", id="1", parent="0")
    return graph_model, root


def _build_nodes(
    nodes: List[Dict[str, Any]],
    positions: Dict[str, NodePosition],
    graph_model: ET.Element,
    root: ET.Element,
) -> Dict[str, Dict[str, Any]]:
    cell_lookup: Dict[str, Dict[str, Any]] = {"graph": graph_model, "root": root}
    used_ids: Dict[str, int] = defaultdict(int)

    for node in nodes:
        node_id = node["id"]
        pos = positions[node_id]
        cell_id = _unique_cell_id(node_id, used_ids)
        label = node.get("name") or node_id
        style = DRAWIO_CHD_STYLE if _is_chd_node(node) else DRAWIO_BASE_STYLE
        cell = ET.SubElement(
            root,
            "mxCell",
            id=cell_id,
            value=label,
            style=style,
            vertex="1",
            parent="1",
        )
        ET.SubElement(
            cell,
            "mxGeometry",
            attrib={
                "x": f"{pos.x}",
                "y": f"{pos.y}",
                "width": f"{DRAWIO_NODE_WIDTH}",
                "height": f"{DRAWIO_NODE_HEIGHT}",
                "as": "geometry",
            },
        )
        cell_lookup[node_id] = {"cell": cell, "position": pos}

    return cell_lookup


def _build_edges(
    edges: List[Dict[str, Any]],
    cell_lookup: Dict[str, Dict[str, Any]],
    classification_map: Dict[str, Dict[str, str]],
) -> None:
    root = cell_lookup["root"]
    counter = 0
    for edge in edges:
        source_meta = cell_lookup.get(edge["from"])
        target_meta = cell_lookup.get(edge["to"])
        if not source_meta or not target_meta:
            continue
        label = edge.get("label") or edge.get("message_id") or ""
        classification = (edge.get("data_classification") or "").lower()
        stroke = classification_map.get(classification, {}).get("color", "#334155")
        edge_cell = ET.SubElement(
            root,
            "mxCell",
            id=f"edge_{counter}",
            value=label,
            style=(
                "edgeStyle=orthogonalEdgeStyle;rounded=1;html=1;endArrow=block;"
                "strokeWidth=2;fontSize=14;labelBackgroundColor=#ffffff;"
                "labelBorderColor=#cbd5e1;"
                f"strokeColor={stroke};fontColor=#0f172a;"
            ),
            edge="1",
            parent="1",
            source=source_meta["cell"].attrib["id"],
            target=target_meta["cell"].attrib["id"],
        )
        counter += 1
        geom = ET.SubElement(edge_cell, "mxGeometry", attrib={"relative": "1", "as": "geometry"})
        start_point, end_point, via_points = _edge_geometry(
            source_meta["position"], target_meta["position"]
        )
        ET.SubElement(
            geom,
            "mxPoint",
            attrib={"x": f"{start_point[0]}", "y": f"{start_point[1]}", "as": "sourcePoint"},
        )
        ET.SubElement(
            geom,
            "mxPoint",
            attrib={"x": f"{end_point[0]}", "y": f"{end_point[1]}", "as": "targetPoint"},
        )
        if via_points:
            array = ET.SubElement(geom, "Array", attrib={"as": "points"})
            for x, y in via_points:
                ET.SubElement(array, "mxPoint", attrib={"x": f"{x}", "y": f"{y}"})


def _edge_geometry(
    source: NodePosition, target: NodePosition
) -> Tuple[Tuple[float, float], Tuple[float, float], List[Tuple[float, float]]]:
    if source.column == target.column:
        start = (
            source.x + DRAWIO_NODE_WIDTH / 2,
            source.y + DRAWIO_NODE_HEIGHT,
        )
        end = (
            target.x + DRAWIO_NODE_WIDTH / 2,
            target.y,
        )
        mid_y = (start[1] + end[1]) / 2
        control = [
            (start[0], start[1] + DRAWIO_STUB_LENGTH / 2),
            (end[0], mid_y),
        ]
        return start, end, control

    going_right = target.x >= source.x
    start = (
        source.x + (DRAWIO_NODE_WIDTH if going_right else 0),
        source.y + DRAWIO_NODE_HEIGHT / 2,
    )
    end = (
        target.x + (0 if going_right else DRAWIO_NODE_WIDTH),
        target.y + DRAWIO_NODE_HEIGHT / 2,
    )
    stub = DRAWIO_STUB_LENGTH if going_right else -DRAWIO_STUB_LENGTH
    control = [
        (start[0] + stub, start[1]),
        (end[0] - stub, end[1]),
    ]
    return start, end, control


def _wrap_cells(flow_id: str, graph_model: ET.Element) -> str:
    mxfile = ET.Element(
        "mxfile",
        attrib={
            "host": "app.diagrams.net",
            "modified": datetime.now(timezone.utc).isoformat(),
            "agent": "dataflows-exporter",
            "version": "24.7.12",
            "type": "device",
        },
    )
    diagram = ET.SubElement(
        mxfile,
        "diagram",
        attrib={
            "id": f"diagram-{flow_id}",
            "name": flow_id,
            "pageWidth": graph_model.attrib.get("pageWidth", str(DRAWIO_PAGE_MIN_WIDTH)),
            "pageHeight": graph_model.attrib.get(
                "pageHeight", str(DRAWIO_PAGE_MIN_HEIGHT)
            ),
            "pageScale": graph_model.attrib.get("pageScale", "1"),
        },
    )
    diagram.append(graph_model)
    xml_str = ET.tostring(mxfile, encoding="utf-8").decode("utf-8")
    return f'<?xml version="1.0" encoding="UTF-8"?>\n{xml_str}'


def _is_datastore(node: Dict[str, Any]) -> bool:
    labels = node.get("labels", [])
    if any(label.lower() == "datastore" for label in labels):
        return True
    layer = (node.get("layer") or "").lower()
    return "data store" in layer


def _is_chd_node(node: Dict[str, Any]) -> bool:
    role = node.get("pci_role") or ""
    return "CHD" in role.upper()


def _unique_cell_id(node_id: str, used: Dict[str, int]) -> str:
    base = "".join(ch if ch.isalnum() else "_" for ch in node_id)
    if not base:
        base = "node"
    if base[0].isdigit():
        base = f"n_{base}"
    count = used[base]
    used[base] += 1
    if count:
        return f"{base}_{count}"
    return base
