# Third party code

`src/protocol/ed25519.cpp` uses the field and group arithmetic of TweetNaCl
(Daniel J. Bernstein, Wesley Janssen, Tanja Lange, Peter Schwabe, Matthew Dempsky and others),
which is in the public domain. It was rewritten as verify-only C++ with these changes:

- the scalar `S` of a signature is rejected unless it is below the group order L (RFC 8032,
  section 5.1.7), which TweetNaCl does not check;
- the curve constants (`D`, `D2`, `X`, `Y`, `I`) were generated again from their definitions
  rather than copied;
- the API takes raw bytes or hex strings, and the hash is the SHA-512 in `src/protocol/sha512.cpp`
  (written from FIPS 180-4).

Nothing is downloaded at build time. The result is tested against the RFC 8032 section 7.1
vectors and against the Python `cryptography` library (`make firmware-test`).
