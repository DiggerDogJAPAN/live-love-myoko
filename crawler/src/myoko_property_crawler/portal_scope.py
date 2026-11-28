"""Municipal coverage established by each portal's reviewed sale feeds."""

SOURCE_MUNICIPALITIES = {
    "suumo": frozenset({"Myoko", "Joetsu", "Shinano Town"}),
    "rakusumu": frozenset({"Myoko", "Joetsu"}),
}
JOETSU_SCOPE_VERSION = "2026-11-28-joetsu"


def joetsu_refreshed(prop):
    """Only observations made by the approved Joetsu crawl qualify."""
    return (prop.source_facts or {}).get("portal_scope_version") == JOETSU_SCOPE_VERSION


def portal_address_eligible(prop):
    from .adapters.portal_common import geographic_scope
    from .adapters import suumo

    municipality, certainty, _ = geographic_scope(prop.address)
    if (certainty != "verified" or municipality != prop.municipality
            or municipality not in SOURCE_MUNICIPALITIES[prop.source_key]):
        return False
    if municipality == "Joetsu" and not joetsu_refreshed(prop):
        return False
    return prop.source_key != "suumo" or suumo.listing_municipality_matches(
        prop.original_listing_url, municipality)
