"""On-device storage drain for the Omi CV1 (offline away-capture), retargeted to V2.

The 2026-07-14 device-fill incident fix (FR-56). ``protocol`` holds the reversed
storage-service constants; ``storage_sync.StorageSync`` drives LIST / READ / STOP against an
already-connected client and recovers stored Opus frames with the crash-safe, block-reset
parse proven in the V1 spike; ``pipeline`` publishes each recovered file as a kind='offline'
session + segment against the task-14 schema; ``orchestrator.SyncOrchestrator`` is the
daemon-resident, NON-STARVABLE drain -- V1's capture-defer policy is deleted, so a live
capture can throttle the drain but never stall it.
"""
