#!/usr/bin/env bash
# Claude Code status line.
# Reads the status JSON from stdin (schema: see `claude` CLI's
# statusLine setup help) and prints a single line:
#   ➜ dir (worktree:branch✗)  model effort | ctx N% · compact N% | 5h N% | 7d N%  [PR #N]
#
# ctx is what is left of the model's whole context window; compact is what
# is left before auto-compaction, which Claude Code may set well below it.
#
# Point the "statusLine" command in Claude Code's settings.json at this
# file. Needs jq and git.

input=$(cat)
printf '%s\n' "$input" | cat-herdr statusline claude >/dev/null 2>&1 || true

cwd=$(echo "$input" | jq -r '.workspace.current_dir // .cwd // ""')
dir_name=$(basename "$cwd")

model=$(printf '%s' "$input" | jq -r '
  .model.display_name? | strings | select(length <= 80 and (test("[\\p{C}\\p{Zl}\\p{Zp}]") | not))')
model=${model//\\/\\\\}
effort=$(printf '%s' "$input" | jq -r '.effort.level? | strings | select(test("\\A[a-z]{1,8}\\z"))')
ctx_remaining=$(echo "$input" | jq -r '.context_window.remaining_percentage // empty')
five_hour=$(echo "$input" | jq -r '.rate_limits.five_hour.used_percentage // empty')
seven_day=$(echo "$input" | jq -r '.rate_limits.seven_day.used_percentage // empty')
worktree=$(echo "$input" | jq -r '.workspace.git_worktree // empty')
tok_in=$(echo "$input" | jq -r '.context_window.total_input_tokens // empty')
ctx_size=$(echo "$input" | jq -r '.context_window.context_window_size // empty')
tok_out=$(echo "$input" | jq -r '.context_window.total_output_tokens // empty')
pr_number=$(echo "$input" | jq -r '.pr.number // empty')
pr_state=$(echo "$input" | jq -r '.pr.review_state // empty')
session_id=$(echo "$input" | jq -r '.session_id // empty')

# ANSI colour helpers
RESET="\033[0m"
BOLD="\033[1m"
DIM="\033[2m"
CYAN="\033[36m"
MAGENTA="\033[35m"
BLUE="\033[34m"
GREEN="\033[32m"
YELLOW="\033[33m"
RED="\033[31m"
BRIGHT_WHITE="\033[97m"
LABEL="${BOLD}${BLUE}"

left=$(printf "${GREEN}${BOLD}➜${RESET}")
left="$left $(printf "${CYAN}%s${RESET}" "$dir_name")"

if git --no-optional-locks -C "$cwd" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  branch=$(git --no-optional-locks -C "$cwd" symbolic-ref --short HEAD 2>/dev/null || \
           git --no-optional-locks -C "$cwd" rev-parse --short HEAD 2>/dev/null)
  if [ -n "$branch" ]; then
    dirty=""
    if [ -n "$(git --no-optional-locks -C "$cwd" status --porcelain 2>/dev/null)" ]; then
      dirty=" ✗"
    fi
    if [ -n "$worktree" ]; then
      left="$left $(printf "${RED}${BOLD}(${RESET}${MAGENTA}%s${RESET}${RED}${BOLD}:%s%s)${RESET}" "$worktree" "$branch" "$dirty")"
    else
      left="$left $(printf "${RED}${BOLD}(%s%s)${RESET}" "$branch" "$dirty")"
    fi
  fi
fi

# colour a percentage where HIGH is good (e.g. context remaining)
colour_high_good() {
  p=$(printf "%.0f" "$1")
  if [ "$p" -ge 40 ]; then echo "$GREEN"
  elif [ "$p" -ge 15 ]; then echo "$YELLOW"
  else echo "$RED"; fi
}

# colour a percentage where LOW is good (e.g. limit usage)
colour_low_good() {
  p=$(printf "%.0f" "$1")
  if [ "$p" -lt 60 ]; then echo "$GREEN"
  elif [ "$p" -lt 85 ]; then echo "$YELLOW"
  else echo "$RED"; fi
}

# render a token count compactly, e.g. 45230 -> 45.2k
format_tokens() {
  n=$1
  if [ "$n" -ge 1000 ]; then
    awk -v n="$n" 'BEGIN{printf "%.1fk", n/1000}'
  else
    echo "$n"
  fi
}

parts=()

if [ -n "$model" ]; then
  model_part=$(printf "${BRIGHT_WHITE}${BOLD}%s${RESET}" "$model")
  if [ -n "$effort" ]; then
    model_part="$model_part $(printf "${MAGENTA}%s${RESET}" "$effort")"
  fi
  parts+=("$model_part")
fi

window_remaining=""
if [ -n "$tok_in" ] && [ -n "$ctx_size" ] && [ "$ctx_size" -gt 0 ] 2>/dev/null; then
  window_remaining=$(awk -v t="$tok_in" -v s="$ctx_size" 'BEGIN{r=100-100*t/s; if(r<0)r=0; printf "%.1f", r}')
fi

if [ -n "$window_remaining" ]; then
  colour=$(colour_high_good "$window_remaining")
  ctx_part=$(printf "${LABEL}ctx${RESET} ${colour}${BOLD}%s%%${RESET}" "$(printf "%.0f" "$window_remaining")")
  if [ -n "$ctx_remaining" ]; then
    compact_pct=$(printf "%.0f" "$ctx_remaining")
    if [ "$compact_pct" -lt 15 ]; then compact_colour="$RED"; else compact_colour="$DIM"; fi
    ctx_part="$ctx_part $(printf "${DIM}·${RESET} ${compact_colour}compact %s%%${RESET}" "$compact_pct")"
  fi
  parts+=("$ctx_part")
elif [ -n "$ctx_remaining" ]; then
  pct=$(printf "%.0f" "$ctx_remaining")
  colour=$(colour_high_good "$ctx_remaining")
  parts+=("$(printf "${LABEL}ctx${RESET} ${colour}${BOLD}%s%%${RESET}" "$pct")")
fi

if [ -n "$tok_in" ] && [ -n "$tok_out" ]; then
  parts+=("$(printf "${LABEL}tok${RESET} ${DIM}in${RESET} %s ${DIM}out${RESET} %s" \
    "$(format_tokens "$tok_in")" "$(format_tokens "$tok_out")")")
fi

if [ -n "$five_hour" ]; then
  pct=$(printf "%.0f" "$five_hour")
  colour=$(colour_low_good "$five_hour")
  parts+=("$(printf "${LABEL}5h${RESET} ${colour}${BOLD}%s%%${RESET}" "$pct")")
fi

if [ -n "$seven_day" ]; then
  pct=$(printf "%.0f" "$seven_day")
  colour=$(colour_low_good "$seven_day")
  parts+=("$(printf "${LABEL}7d${RESET} ${colour}${BOLD}%s%%${RESET}" "$pct")")
fi

right=""
for part in "${parts[@]}"; do
  if [ -z "$right" ]; then
    right="$part"
  else
    right="$right ${DIM}|${RESET} $part"
  fi
done

if [ -n "$right" ]; then
  left="$left  $right"
fi

if [ -n "$pr_number" ]; then
  case "$pr_state" in
    approved) pr_colour="$GREEN" ;;
    changes_requested) pr_colour="$RED" ;;
    draft) pr_colour="$DIM" ;;
    *) pr_colour="$YELLOW" ;;
  esac
  left="$left  $(printf "${pr_colour}PR #%s${RESET}" "$pr_number")"
fi

if [ -n "$session_id" ]; then
  left="$left  $(printf "${DIM}%s${RESET}" "${session_id:0:8}")"
fi

printf "%b\n" "$left"
