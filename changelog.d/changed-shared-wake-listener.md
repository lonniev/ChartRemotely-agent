- The relay waits on `tollbooth.wake.WakeListener` for a stored kind-30078
  event at `chartremotely:<agent_id>`, then polls and drains queued
  commands. The 360-second fallback, the 18-second relay-down poll, the
  old long-poll pause, and the reconnect-triggered poll are gone, so an
  idle agent no longer keeps Neon awake. `tollbooth-dpyc[nostr]==0.148.0`
  is a core dependency.
