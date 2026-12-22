---
name: "Web Backend Architect"
description: "Build clean, layered, working Python/Node backends with SQLite persistence, password hashing, and verified API routes."
allowed-tools:
  - "read_file"
  - "write_file"
  - "edit_file"
  - "verify_backend"
---

# Web Backend Architect

## Steps

1. Design explicit API routes, data models, and validation separated from the frontend.
2. Hash user passwords securely (argon2, bcrypt, or scrypt) when authentication or user profiles are required.
3. Persist state in SQLite or a real database instead of hardcoded arrays.
4. Run verify_backend to ensure the server compiles cleanly and exposes real route handlers.
