#!/bin/sh
# SPDX-License-Identifier: CC0-1.0
# Filter an unknown text stream for one fixed token.
echo "$PAYLOAD" | grep -F token
