# Invariants
Preserve CF-Connecting-IP, X-Real-IP, X-Forwarded-For and request.client.host
in that priority. Keep detection independent from response handling. Do not
use forwarded claims as verified identity or log credentials.
