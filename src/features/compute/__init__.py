"""ArtCompute Modal compute grants: catalog, key handling, and Modal provider.

Submodules are imported explicitly by callers (``from src.features.compute.catalog
import ...``) rather than re-exported here, so importing the package never pulls
in the Modal SDK.

- ``catalog``: versioned GPU catalog + billing math.
- ``keys``: ephemeral SSH keypairs and public-key validation.
- ``modal_provider``: ``ComputeProvider`` protocol and the Modal implementation.
- ``compute_store``: ``ComputeStore`` — async (``asyncio.to_thread``) facade over
  the ``DatabaseHandler`` compute accessors, plus ``ComputeStoreProtocol`` for fakes.
"""
