"""Filters for data included in the frozen application."""

GMAIL_DISCOVERY_DOCUMENT = (
    "googleapiclient/discovery_cache/documents/gmail.v1.json"
)
DISCOVERY_DOCUMENTS = "googleapiclient/discovery_cache/documents/"


def filter_bundle_data(data):
    result = []
    gmail_found = False
    for item in data:
        destination = item[0].replace("\\", "/")
        if destination.startswith("torch/lib/") and destination.lower().endswith(".lib"):
            continue
        if destination.startswith(DISCOVERY_DOCUMENTS) and destination.endswith(".json"):
            if destination != GMAIL_DISCOVERY_DOCUMENT:
                continue
            gmail_found = True
        result.append(item)
    if not gmail_found:
        raise ValueError("Gmail API discovery document is missing from the bundle")
    return result
