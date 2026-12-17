#!/bin/sh
# A hill-climbing optimizer in POSIX sh, with no library. It needs curl and jq.
#
# Each round asks the Proposer for one edit of the best candidate, runs the new
# candidate on every case, scores the runs, and keeps it when its total is
# higher. Each call id is stable ("round-3-edit"), so a runner answers the
# finished calls of a restarted program from its step log. Try it on the toy
# task from this folder:
#
#   python -m openascent.optimize -- ./optimizer.sh
set -eu

# step <name> <call id> <items JSON>: POST one step call and print its result list.
# A failed call stops the optimizer: sh has no pipefail, so each part is checked.
step() {
    name=$(printf '%s' "$1" | tr '[:lower:]' '[:upper:]')
    eval "url=\${ASCENT_STAGE_${name}_URL:-}"
    [ -n "$url" ] || { echo "ASCENT_STAGE_${name}_URL is not set" >&2; exit 1; }
    body=$(jq -nc --arg id "$2" --argjson items "$3" '{input: {call_id: $id, items: $items}}')
    answer=$(printf '%s' "$body" |
        curl -sSf -X POST "$url" -H 'Content-Type: application/json' --data-binary @-) || exit 1
    printf '%s\n' "$answer" | jq -ec '.output.items' || exit 1
}

# score <candidate> <round>: print the total score of a candidate on every case.
score() {
    items=$(jq -nc --arg c "$1" --argjson n "$cases" '[range($n) | {candidate: $c, case: .}]')
    runs=$(step run "round-$2-run" "$items")
    evals=$(step eval "round-$2-eval" "$(printf '%s\n' "$runs" | jq -c '[.[] | {run: .run}]')")
    printf '%s\n' "$evals" | jq --argjson worst "$worst" '[.[] | .score // $worst] | add'
}

# better <a> <b>: true when the total a beats the total b in the run's direction.
better() {
    jq -en --argjson a "$1" --argjson b "$2" --arg d "$direction" \
        'if $d == "minimize" then $a < $b else $a > $b end' > /dev/null
}

best=$(jq -r '.input.baseline' "$ASCENT_INPUT")
cases=$(jq -r '.input.cases' "$ASCENT_INPUT")
rounds=$(jq -r '.input.budget.edits // 4' "$ASCENT_INPUT")
direction=$(jq -r '.input.direction // "maximize"' "$ASCENT_INPUT")
# A failed run or eval counts as the worst score.
if [ "$direction" = minimize ]; then worst=1e9; else worst=-1e9; fi
best_score=$(score "$best" 0)

round=1
while [ "$round" -le "$rounds" ]; do
    items=$(jq -nc --arg p "$best" --argjson r "$round" '[{parents: [$p], context: {round: $r}}]')
    edits=$(step edit "round-$round-edit" "$items")
    candidate=$(printf '%s\n' "$edits" | jq -r '.[0].candidate // empty')
    if [ -n "$candidate" ]; then
        total=$(score "$candidate" "$round")
        if better "$total" "$best_score"; then
            best=$candidate
            best_score=$total
        fi
    fi
    round=$((round + 1))
done

step log "log-after-$rounds-rounds" "$(jq -nc --arg b "$best" '[{event: "hill-climb", fields: {best: $b}}]')" > /dev/null
jq -nc --arg b "$best" --argjson s "$best_score" '{output: {best: $b, score: $s}}' > "$ASCENT_OUTPUT"
