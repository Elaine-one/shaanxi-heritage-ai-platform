"""Pure transformations shared by the owner-scoped working-draft tools."""

from Agent.domain.itinerary.travel_planning import ItineraryDay, LocationRef, LocationSource


_ROUTELESS_KINDS = frozenset({"transport"})


def text_location(text, *, source=LocationSource.DRAFT):
    value = text.strip() if isinstance(text, str) else ""
    if not value:
        return None
    return LocationRef(raw_text=value, name=value, source=source)


def routeable(item):
    return item.kind not in _ROUTELESS_KINDS and bool(item.location_ref or item.location.strip())


def route_name(item):
    if item.location_ref is not None:
        return item.location_ref.name
    return item.location.strip() or item.title


def adjacent_route_pairs(itinerary):
    """Return ordered routeable activity edges, including origin → first item."""
    ordered = [item for day in itinerary.days for item in day.items if routeable(item)]
    pairs = {(None, ordered[0].activity_id)} if ordered else set()
    pairs.update((left.activity_id, right.activity_id)
                 for left, right in zip(ordered, ordered[1:]))
    return pairs


def filter_stale_route_facts(old, new):
    """Retain only tool facts whose endpoints still match an adjacent pair."""
    valid_pairs = adjacent_route_pairs(new)
    lookup = {item.activity_id: item for day in new.days for item in day.items}
    kept = []
    invalidated = 0
    for leg in old.legs:
        pair = (leg.from_activity_id, leg.to_activity_id)
        dest = lookup.get(leg.to_activity_id) if leg.to_activity_id else None
        source = lookup.get(leg.from_activity_id) if leg.from_activity_id else None
        source_name = old.origin.name if leg.from_activity_id is None else (
            route_name(source) if source else None
        )
        if (pair in valid_pairs and dest is not None
                and source_name == leg.from_location.name
                and route_name(dest) == leg.to_location.name):
            kept.append(leg)
        else:
            invalidated += 1
    return tuple(kept), invalidated


def ensure_day(days, day_index):
    mapping = {day.day_index: day for day in days}
    mapping.setdefault(day_index, ItineraryDay(day_index=day_index))
    return [mapping[index] for index in sorted(mapping)]


def day_position(days, day_index):
    return next((idx for idx, day in enumerate(days) if day.day_index == day_index), None)


def insertion_position(items, position):
    position = len(items) if position is None else position
    if isinstance(position, bool) or not isinstance(position, int) or not 0 <= position <= len(items):
        raise ValueError("position")
    return position
