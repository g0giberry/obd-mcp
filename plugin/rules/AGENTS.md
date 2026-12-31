# OBD-II Safety Rules

- Always prefer read-only diagnostics (`obd_vehicle_summary`, `obd_probe_vehicle_capabilities`, `obd_read_dtcs`, `obd_read_enhanced_dtcs`, `obd_read_sensors`, `obd_read_enhanced_pids`, `obd_record_trace`, `obd_read_mode06`, `obd_start_watch`, `obd_capture_watch`, `obd_stop_watch`, `obd_list_profiles`, `obd_get_profile`, `obd_list_sessions`, `obd_get_session`).
- Never call `obd_clear_dtcs(confirm=True)` unless the user explicitly instructs you to clear trouble codes and confirms the vehicle is parked/stationary (also gated server-side by `OBD2_ALLOW_CLEAR_DTCS=1` with a fail-closed speed check and automatic pre-clear SQLite backup). Clearing codes resets I/M readiness monitors and erases freeze-frame evidence.
- Never call `obd_raw_command(..., allow_write=True)` without explicit user confirmation of the exact command and purpose (also gated server-side by `OBD2_ALLOW_RAW_WRITES=1`, including session control service `10`).
