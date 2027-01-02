#!/bin/sh
telechant_install() (
    set -eu
    case "$(uname -s):$(uname -m)" in
        Darwin:arm64|Darwin:x86_64|Linux:aarch64|Linux:arm64|Linux:x86_64) ;;
        *) echo "TeleChant requires macOS, Linux, or WSL on x86-64 or ARM64." >&2; exit 1 ;;
    esac

    installer=
    if [ "${TELECHANT_INSTALLER+x}" = x ]; then
        case "$TELECHANT_INSTALLER" in
            /*) if [ -f "$TELECHANT_INSTALLER" ]; then installer=$TELECHANT_INSTALLER; fi ;;
        esac
        if [ -z "$installer" ]; then
            echo "TELECHANT_INSTALLER must be an existing absolute file path." >&2
            exit 1
        fi
    fi

    printf 'TeleChant will install uv if needed, Python 3.13, and TeleChant in %s.\n' "${TELECHANT_HOME:-$HOME/TeleChant}"
    show_install_confirmation() {
        printf '%s\n' \
            'Setup uses uv-managed Python and downloads uv from astral.sh if needed.' \
            'The default installer comes from telechant.com. Release packages come from GitHub.' \
            'Third-party notices are available at' \
            'https://github.com/TeleChant/telechant-bot/blob/main/THIRD_PARTY_LICENSES.md' &&
            printf 'Continue with TeleChant installation? [y/N] '
    }

    # Keep stdin available for the script when it is piped into sh.
    if ! {
        if ! show_install_confirmation >/dev/tty; then
            if [ -t 4 ]; then
                show_install_confirmation >&4 || exit 1
            elif [ -t 1 ]; then
                show_install_confirmation || exit 1
            else
                printf 'Could not display the installation prompt on a terminal.\n' >&4
                exit 1
            fi
        fi
        IFS= read -r answer <&3 || exit 1
        case "$answer" in y|Y) ;; *) exit 1 ;; esac
    } 4>&2 2>/dev/null 3</dev/tty; then
        # A failed open can also mean that access to an attached terminal was denied.
        if terminal=$(ps -p "$$" -o tty= 2>/dev/null); then
            case "$terminal" in
                *[![:space:]?]*)
                    printf 'Could not read installation confirmation from the terminal.\n' >&2
                    exit 1
                    ;;
            esac
        elif [ -t 0 ] || [ -t 1 ] || [ -t 2 ]; then
            printf 'Could not read installation confirmation from the terminal.\n' >&2
            exit 1
        fi
    fi

    fail() { printf '%s\n' "$1" >&2; exit "${2:-1}"; }

    tmp=$(mktemp -d) || fail "Could not create a temporary folder. Check your temporary folder permissions, then try again."
    trap 'rm -rf "$tmp"' 0
    trap 'exit 130' INT
    trap 'exit 1' HUP
    trap 'exit 143' TERM

    find_uv() (
        IFS=:
        set -f
        for folder in ${PATH-} "$HOME/.local/bin" "$HOME/.cargo/bin"; do
            case "$folder" in
                /*) ;;
                *) continue ;;
            esac
            [ -f "$folder/uv" ] && [ -x "$folder/uv" ] || continue
            directory=$(CDPATH= cd -P "$folder" && pwd -P) || continue
            for active in "${VIRTUAL_ENV-}" "${CONDA_PREFIX-}"; do
                case "$active" in
                    /*) root=$(CDPATH= cd -P "$active" 2>/dev/null && pwd -P) || continue ;;
                    *) continue ;;
                esac
                case "$folder/" in "${active%/}/"*) continue 2 ;; esac
                case "$directory/" in "${root%/}/"*) continue 2 ;; esac
            done
            printf '%s\n' "$folder/uv"
            return
        done
        return 1
    )

    if ! uv_bin=$(find_uv); then
        curl -LsSf --proto '=https' --proto-redir '=https' --max-time 60 \
            https://astral.sh/uv/0.14.0/install.sh -o "$tmp/uv.sh" 2>/dev/null ||
            fail "Could not download uv from astral.sh. Check your connection, then run the same command again."
        uv_error="Could not install uv. Install uv from astral.sh, then run the same command again."
        (
            unset UV_UNMANAGED_INSTALL
            UV_INSTALL_DIR="$HOME/.local/bin" UV_NO_MODIFY_PATH=1 sh "$tmp/uv.sh"
        ) </dev/null >/dev/null 2>&1 || fail "$uv_error"
        uv_bin=$(find_uv) || fail "$uv_error"
    fi

    if [ -z "$installer" ]; then
        installer=$tmp/install.py
        curl -LsSf --proto '=https' --proto-redir '=https' --max-time 60 \
            https://telechant.com/install.py -o "$installer" 2>/dev/null ||
            fail "Could not download the TeleChant installer from telechant.com. Check your connection, then run the same command again."
    fi
    run_uv() (
        cd "$tmp" || return
        exported=$(env) || return
        names=$(printf '%s\n' "$exported" | sed -n 's/^\(UV_[A-Za-z0-9_]*\)=.*/\1/p') || return
        for name in $names; do
            [ "$name" = UV_CACHE_DIR ] || unset "$name"
        done
        unset VIRTUAL_ENV CONDA_PREFIX PYTHONHOME PYTHONPATH
        # Variables, because uv before 0.8 rejects the matching options.
        UV_PYTHON_PREFERENCE=only-managed UV_PYTHON_INSTALL_BIN=0 UV_PYTHON_INSTALL_REGISTRY=0 \
            "$uv_bin" "$@" </dev/null
    )
    run_uv python install --no-config 3.13 ||
        fail "Could not install Python 3.13 with uv. Check your connection or update uv from astral.sh, then try again."
    python=$(run_uv python find --no-config --no-project --system 3.13) ||
        fail "Could not locate uv-managed Python 3.13. Update uv from astral.sh, then try again."
    case "$python" in
        /*) [ -f "$python" ] && [ -x "$python" ] || fail "uv did not return a usable Python path. Update uv, then try again." ;;
        *) fail "uv did not return an absolute Python path. Update uv, then try again." ;;
    esac
    UV=$uv_bin TELECHANT_INSTALL_STATUS=$tmp/explained \
        "$python" -I "$installer" </dev/null || {
        status=$?
        [ ! -f "$tmp/explained" ] ||
            exit "$status"
        fail "Could not run the TeleChant installer with Python 3.13. Run the same command again." "$status"
    }
)
telechant_install
