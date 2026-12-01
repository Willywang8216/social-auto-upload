"""Route groups extracted from ``sau_backend``.

Each blueprint is one slice of the monolith. ``sau_app.extensions`` registers
them on the application built by ``create_app``; ``replay_routes`` skips
blueprint-qualified endpoints, so a route lives in exactly one place.
"""
