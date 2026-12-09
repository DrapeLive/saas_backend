from collections import defaultdict


def invoice_document_rows(invoice):
    items = sorted(
        invoice.items.all(),
        key=lambda item: ((item.presentation or {}).get("position") or 0, str(item.pk)),
    )
    order_lines = defaultdict(list)
    if invoice.order_id and any(item.presentation is None for item in items):
        for line in invoice.order.items.order_by("created_at", "pk"):
            order_lines[_key(line, line.product_name)].append(line)

    groups = {}
    for position, item in enumerate(items):
        metadata = item.presentation
        if metadata is None:
            matches = order_lines.get(_key(item, item.description), [])
            # Identical old lines cannot be matched reliably to a colour or size.
            metadata = (
                invoice_line_presentation(matches.pop()) if len(matches) == 1 else {}
            )
        size_range = metadata.get("size_range", "")
        group_id = metadata.get("group_id")
        key = (
            (group_id, size_range, _key(item, item.description))
            if group_id and size_range
            else (position,)
        )
        if key not in groups:
            details = [metadata.get("color_name"), size_range or metadata.get("size")]
            description = " · ".join([item.description, *filter(None, details)])
            groups[key] = {
                "description": description,
                "hsn_code": item.hsn_code,
                "quantity": str(item.quantity),
                "unit_price": str(item.unit_price),
                "gst_rate": str(item.gst_rate),
                "line_total": item.line_total,
            }
        else:
            groups[key]["quantity"] = f"{item.quantity}/size"
            groups[key]["line_total"] += item.line_total
    return [{**row, "line_total": str(row["line_total"])} for row in groups.values()]


def invoice_line_presentation(item, position=None):
    return {
        "group_id": str(item.group_id),
        "size_range": item.size_range,
        "size": item.size,
        "color_name": item.color_name,
        "position": position,
    }


def _key(item, description):
    return (
        description,
        item.hsn_code,
        item.quantity,
        item.unit_price,
        item.discount_pct,
        item.gst_rate,
        item.line_total,
    )
