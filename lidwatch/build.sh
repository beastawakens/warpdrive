#!/bin/sh
# Builds lidwatch/lidwatch from LidWatch.swift.
set -e
cd "$(dirname "$0")"
swiftc -O LidWatch.swift -o lidwatch
