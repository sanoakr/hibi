#!/usr/bin/env fish
# hibi の launchd ジョブを入れる（サーバーで実行）。kioku の scripts/install.fish と同じ形。
#
#   fish scripts/install.fish                  # uv sync のあと、launchd/*.plist.in を ~/Library/LaunchAgents に書き出して登録する
#   fish scripts/install.fish --render DIR     # plist を DIR に書き出すだけ（確認用。何も入れない）
#
# ジョブ: backup（毎日 6:05 の正本のバックアップ）、health（毎日 6:15 の点検）、collect（15 分ごとの取り込み）、brief（毎朝 6:30、届かなければ 6:45 に再送）、server（Web UI、常駐）

set -l repo (path resolve (status dirname)/..)
set -l jobs backup health collect brief server

function _render -a repo src dst
    string replace -a @REPO@ $repo (string replace -a @HOME@ $HOME (cat $src)) > $dst
end

if test "$argv[1]" = --render
    set -l render $argv[2]
    test -n "$render"; or begin
        echo "使い方: fish scripts/install.fish --render DIR" >&2
        exit 1
    end
    mkdir -p $render
    for job in $jobs
        _render $repo $repo/launchd/org.hibi.$job.plist.in $render/org.hibi.$job.plist
        and echo "rendered $render/org.hibi.$job.plist"
    end
    exit 0
end

uv sync --project $repo --quiet; or exit 1
mkdir -p $HOME/Library/Logs/hibi $HOME/Library/LaunchAgents

for job in $jobs
    set -l plist $HOME/Library/LaunchAgents/org.hibi.$job.plist
    _render $repo $repo/launchd/org.hibi.$job.plist.in $plist; or exit 1
    plutil -lint $plist >/dev/null; or exit 1
    launchctl bootout gui/(id -u)/org.hibi.$job 2>/dev/null
    # 外し終わるのを待ってから登録する（待たないと「入出力エラー」で登録に失敗することがある）
    for i in (seq 10)
        launchctl list | string match -q "*org.hibi.$job"; or break
        sleep 1
    end
    set -l registered 0
    for i in 1 2 3
        if launchctl bootstrap gui/(id -u) $plist 2>/dev/null
            set registered 1
            break
        end
        sleep 2
    end
    if test $registered = 0
        echo "登録に失敗: org.hibi.$job" >&2
        exit 1
    end
    echo "登録: org.hibi.$job"
end
