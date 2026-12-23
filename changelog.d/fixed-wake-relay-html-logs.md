- A Nostr relay that answers the wake handshake with an HTML 502/503 page
  no longer dumps that page into the relay log. The disconnect is one short
  line (status and reason), and the same failure is not repeated on every
  retry.
