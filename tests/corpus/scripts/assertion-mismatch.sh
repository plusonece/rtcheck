#!/bin/sh
# SPDX-License-Identifier: CC0-1.0
# @assert_output "echo result" : "expected"
# This deliberate fixture violates its declared output assertion.
echo input | echo result
