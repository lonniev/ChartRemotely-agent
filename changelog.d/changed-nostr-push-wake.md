- The relay no longer holds `POST /agent/poll` open around the clock. Once
  the operator returns a `wake` object, the agent keeps a Nostr subscription
  open, verifies the signed kind-24101 ping, and polls only then — or every
  360 seconds, or every 18 seconds while every relay is down. An older
  operator that omits `wake` still works: a held poll is followed at once,
  and a fast empty answer pauses a few seconds instead of spinning.
