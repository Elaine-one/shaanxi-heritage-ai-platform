"""Return-route facts stay separate; the model decides whether/where to rest."""

from Agent.domain.return_planning import attach_return


async def attach_supported_return(itinerary, direct_leg, routes, poi,
                                  cancel_check=None, *, return_start_minutes=None):
    """Attach the actual direct route without auto-inserting lodging or days.

    POI/route providers remain available as explicit read tools. The planner no
    longer applies a fixed daily-load threshold to invent a rest-day placement.
    """
    if cancel_check:
        cancel_check()
    return attach_return(itinerary, direct_leg, start_minutes=return_start_minutes)
