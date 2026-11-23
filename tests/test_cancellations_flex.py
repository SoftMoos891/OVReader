"""U-flex-ritten zonder reservering meldt de feed als CANCELED; dat is geen uitval."""
from google.transit import gtfs_realtime_pb2

from app.gtfs_rt import parse_cancellations


class _Index:
    routes = {
        "r12": {"short_name": "12"},
        "rflex": {"short_name": "Flex"},
        "rwa": {"short_name": "A"},
    }

    def route_id_for(self, trip_id, route_id, realtime_trip_id=None):
        return route_id if route_id in self.routes else None


def _feed(*routes):
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    for i, route in enumerate(routes):
        e = feed.entity.add()
        e.id = str(i)
        e.trip_update.trip.trip_id = f"t{i}"
        e.trip_update.trip.route_id = route
        e.trip_update.trip.start_date = "20261123"
        e.trip_update.trip.schedule_relationship = gtfs_realtime_pb2.TripDescriptor.CANCELED
    return feed


def test_flex_telt_niet_als_uitval():
    uit = parse_cancellations(_feed("r12", "rflex", "rwa", "onbekend"), _Index())
    assert [c["route_id"] for c in uit] == ["r12"]
    assert uit[0]["service_date"] == "2026-11-23"
