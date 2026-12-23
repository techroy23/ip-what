# HTTP logging

The Docker command disables duplicate Uvicorn access lines. For manual launches
use uvicorn app:app --no-access-log. Parser failures before ASGI stay in Uvicorn.
The application emits a timestamp and logger prefix followed by one JSON object.
ms measures ASGI processing time. lookup_country describes the looked-up IP.
issue indicates degraded enrichment, which may accompany a 200.
Query strings, cookies and raw forwarding headers are omitted. User agents and
paths are escaped and capped at 160 characters. Logs contain IP addresses.

LOG_LEVEL defaults to INFO. WARNING hides normal requests. Per process, fixed
60-second windows start with traffic. LOG_REQUEST_LIMIT (120), LOG_ERROR_LIMIT
(20 responses >=400) and LOG_PATH_LIMIT (10 distinct 404 paths, maximum 100)
flag the first crossing per peer and visitor pair. Each window holds at most
4096 client entries and 4096 warning signatures. New entries beyond capacity
skip tracking. A repeat_summary reports additional matches at rollover or
graceful shutdown. Failed health checks and server errors always log separately
at ERROR. Header mismatch compares parseable first addresses only.
