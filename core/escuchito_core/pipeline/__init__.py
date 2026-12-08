"""Session and segment lifecycle state machines (plan task 14).

The frozen v1 schema (db/schema.sql) is the data model; this package holds the
state machines that drive rows through it: sessions open/close/void, deliberate
stop with a mute-resume window, idle auto-close, seamless segment-only rotation,
micro-discard of sub-viable captures, and crash re-attach. Time is injectable
(every entry point reads an injected ``now`` callable) so behaviour is
deterministic under test with no wall-clock sleeps.
"""
