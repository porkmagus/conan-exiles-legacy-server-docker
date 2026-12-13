#!/bin/bash
# Minimal SteamCMD stand-in for integration tests.
#
# Honours the same arguments the runtime uses and writes the same artefacts a
# real install would leave behind (appmanifest + shipping executable), so the
# runtime's verification logic is exercised for real.
#
# Workshop support exists so the incremental-sync gates can assert *observed*
# behaviour instead of a mocked counter:
#
#   FAKE_WORKSHOP_ITEMS   comma list of item ids that exist upstream
#   FAKE_WORKSHOP_REVISION  bump to simulate an upstream content change
#   FAKE_WORKSHOP_CHANGED   comma list of ids to move upstream on their own
#   FAKE_WORKSHOP_BYTES    base pak size; each item gets a size derived from it
#   FAKE_STEAMCMD_LEDGER   append one JSON line per invocation (argv, items,
#                          bytes written, whether "validate" was requested)
#   FAKE_STEAMCMD_MODE     ok | sleep | fail | fail-twice | offline
set -euo pipefail

state="${FAKE_STEAMCMD_STATE:-/tmp/fake-steamcmd-state}"
mode="${FAKE_STEAMCMD_MODE:-ok}"
ledger="${FAKE_STEAMCMD_LEDGER:-}"

count=0
if [[ -f "$state" ]]; then
    count="$(cat "$state")"
fi
printf '%s\n' "$((count + 1))" > "$state"

case "$mode" in
    sleep)
        sleep 30
        ;;
    fail)
        echo "Error! App '443030' state is 0x202 after update job."
        exit 1
        ;;
    fail-twice)
        if (( count < 2 )); then
            echo "Error! App '443030' state is 0x202 after update job."
            exit 1
        fi
        ;;
    offline)
        echo "ERROR! Failed to get application info (No connection)"
        exit 8
        ;;
esac

args=" $* "
case "$args" in
    *app_info_print*)
        cat <<'APPMANIFEST'
"443030"
{
	"common"
	{
		"name"		"Conan Exiles Dedicated Server"
	}
	"depots"
	{
		"branches"
		{
			"public"
			{
				"buildid"		"999"
			}
			"conan-exiles-legacy"
			{
				"buildid"		"424242"
			}
		}
	}
}
APPMANIFEST
        ;;
    *runscript*)
        script=""
        previous=""
        for argument in "$@"; do
            if [[ "$previous" == "+runscript" ]]; then
                script="$argument"
            fi
            previous="$argument"
        done
        # Honour the script's own force_install_dir, exactly as SteamCMD does:
        # the runtime downloads Workshop items into a staging tree, not the game
        # root, and the mock has to end up where the runtime looks.
        install="${FAKE_INSTALL_DIR:-/conanexiles}"
        if [[ -n "$script" && -f "$script" ]]; then
            scripted="$(awk '$1 == "force_install_dir" { print $2; exit }' "$script")"
            [[ -n "$scripted" ]] && install="$scripted"
        fi

        if [[ -n "$script" && -f "$script" ]] && grep -q "workshop_download_item" "$script"; then
            revision="${FAKE_WORKSHOP_REVISION:-1}"
            changed="${FAKE_WORKSHOP_CHANGED:-}"
            base="${FAKE_WORKSHOP_BYTES:-4096}"
            available="${FAKE_WORKSHOP_ITEMS:-}"
            requests=0
            bytes_written=0
            json_ids=""
            used_validate=false
            workshop_app=440900
            while read -r command app item extra; do
                [[ "$command" == "workshop_download_item" ]] || continue
                [[ "$app" == "$workshop_app" ]] || continue
                requests=$((requests + 1))
                json_ids="${json_ids:+$json_ids,}\"$item\""
                [[ "${extra:-}" == "validate" ]] && used_validate=true
                if [[ -n "$available" && ",$available," != *",$item,"* ]]; then
                    echo "ERROR! Failed to download workshop item $item (no such item)"
                    continue
                fi
                # Deterministic but distinct size per item, so a delta test can
                # tell "one item transferred" from "the whole pack did".
                size=$(( base + (item % 7) * (base / 4) ))
                directory="$install/steamapps/workshop/content/440900/$item"
                mkdir -p "$directory"
                # One item can be moved upstream without touching the others, so
                # "exactly one transfer" is a real observation, not a guess.
                item_revision="$revision"
                if [[ -n "$changed" && ",$changed," == *",$item,"* ]]; then
                    item_revision="$((revision + 1))"
                fi
                printf 'pak-%s-r%s-%s' "$item" "$item_revision" "$(printf '%*s' "$size" '')" \
                    > "$directory/mod_${item}.pak"
                mkdir -p "$directory/Sub"
                printf 'extra-%s-r%s' "$item" "$item_revision" > "$directory/Sub/extra_${item}.pak"
                bytes_written=$((bytes_written + size))
                echo "Downloading item $item ..."
                echo "Success. Downloaded item $item to \"$directory\""
            done < "$script"
            if [[ -n "$ledger" ]]; then
                printf '{"purpose":"workshop","items":[%s],"requests":%s,"bytes":%s,"validate":%s}\n' \
                    "$json_ids" "$requests" "$bytes_written" \
                    "$([[ $used_validate == true ]] && echo true || echo false)" >>"$ledger"
            fi
            echo "Success! App '443030' fully installed."
            exit 0
        fi

        mkdir -p "$install/steamapps" "$install/ConanSandbox/Binaries/Win64"
        printf '"AppState"\n{\n\t"appid"\t"443030"\n\t"buildid"\t"424242"\n}\n' \
            > "$install/steamapps/appmanifest_443030.acf"
        printf 'MZ' > "$install/ConanSandbox/Binaries/Win64/ConanSandboxServer-Win64-Shipping.exe"
        echo "Success! App '443030' fully installed."
        ;;
esac

exit 0
