# Local patch to mbedTLS 3.6.8

- `library/x509.c` (`mbedtls_x509_get_time`): accepts X.680 `UTCTime` / `GeneralizedTime` strings carrying a `±HHMM` timezone offset (17/19 bytes) in addition to `Z`. Legacy Google Automotive Link / Android Auto head-unit certificates use `-0700` instead of `Z`, and the original DER bytes must be sent unchanged on the TLS handshake.
