#!/usr/bin/env bash
# Source this before a shell suite can execute notification transports.

install_test_delivery_guard() {
    local tests_dir
    tests_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    if [[ -z "${SUBSWITCH_TEST_DELIVERY_LOG:-}" ]]; then
        SUBSWITCH_TEST_DELIVERY_LOG="$(mktemp /tmp/subswitch-test-deliveries.XXXXXX)"
        export SUBSWITCH_TEST_DELIVERY_LOG
    fi
    PATH="$tests_dir/fake-delivery-bin:${PATH:-}"
    SUBSWITCH_WACLI_BIN="$tests_dir/fake-delivery-bin/wacli"
    # Tests must never inherit a developer's real notification command.
    SUBSWITCH_ALERT_COMMAND="$tests_dir/fake-delivery-bin/forge-alert"
    export PATH SUBSWITCH_WACLI_BIN SUBSWITCH_ALERT_COMMAND
}

assert_fake_delivery_transport() {
    local command_line="$1" executable resolved tests_dir
    tests_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    # Test commands are intentionally simple argv strings; a command with a
    # whitespace-bearing executable is rejected instead of being evaluated.
    read -r executable _ <<< "$command_line"
    [[ -n "$executable" ]] || {
        printf 'FAIL: empty delivery command\n' >&2
        return 1
    }
    if [[ "$executable" == */* ]]; then
        resolved="$(readlink -f "$executable")"
    else
        resolved="$(readlink -f "$(command -v "$executable")")"
    fi
    [[ "$resolved" == "$tests_dir/fake-delivery-bin/"* ]] || {
        printf 'FAIL: delivery transport escapes fake bin: %s -> %s\n' \
            "$command_line" "$resolved" >&2
        return 1
    }
}

assert_fake_delivery_transports() {
    assert_fake_delivery_transport "$SUBSWITCH_WACLI_BIN"
    assert_fake_delivery_transport wacli
    assert_fake_delivery_transport osascript
    assert_fake_delivery_transport forge-alert
    assert_fake_delivery_transport "$SUBSWITCH_ALERT_COMMAND"
}
