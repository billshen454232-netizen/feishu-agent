#!/bin/bash
server_id=$1
NEW_SEASON=$2
NEW_SCENARIO=$3

# 获取目标服务器ip
REMOTE_HOST=$(awk -F '=' -v key="$server_id"_game '$1 == key {print $2}' config.ini)
CONFIG_FILE="/data/app/etc/nslg_game.lua"

if [[ $2 == --formal-open-time ]]; then
    if [[ $# != 3 || ! $server_id =~ ^[0-9]{3,8}$ || ! $3 =~ ^[0-9]{9,12}$ ]]; then
        echo "用法：modify_game_config.sh <server_id> --formal-open-time <timestamp>" >&2
        exit 1
    fi

    open_time=$(TZ=UTC-8 date -d "@$3" '+%Y-%m-%d/%H:%M:%S') || exit 1
    if [[ ! $open_time =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}/[0-9]{2}:[0-9]{2}:[0-9]{2}$ ]]; then
        echo "错误：正式开服时间超出配置支持的范围" >&2
        exit 1
    fi
    if [[ -z $REMOTE_HOST || $REMOTE_HOST =~ [[:space:]] ]] ||
        ! debug_time=$(ssh "root@$REMOTE_HOST" 'cat /data/app/game-server/server_common/Debug_ServerStartTime.lua' 2>/dev/null) ||
        [[ ! $debug_time =~ ^[[:space:]]*return[[:blank:]]+([0-9]{9,12})[[:space:]]*$ ]]; then
        echo "错误：无法核实目标服的模拟开服时间" >&2
        exit 1
    fi
    if (( 10#$3 <= 10#${BASH_REMATCH[1]} )); then
        echo "错误：正式开服时间必须晚于模拟开服时间" >&2
        exit 1
    fi

    if ! bash script_helper/modify_remote_config.sh -s "$server_id" -p after -b yes \
        -f "$CONFIG_FILE" -k NSLG_OPEN_SERVER_TIME -v "\"$open_time\"" -a add >/dev/null 2>&1; then
        echo "错误：配置修改命令失败，请核对目标服配置" >&2
        exit 1
    fi
    if ! rendered=$(ssh "root@$REMOTE_HOST" "grep -E '^[[:blank:]]*NSLG_OPEN_SERVER_TIME[[:blank:]]*=' $CONFIG_FILE" 2>/dev/null) ||
        [[ $rendered != "NSLG_OPEN_SERVER_TIME = \"$open_time\"" ]]; then
        echo "错误：正式开服时间回读未通过，请核对目标服配置" >&2
        exit 1
    fi
    printf '%s 服正式开服时间已写入并回读一致（北京时间）：%s\n' "$server_id" "$open_time"
    exit 0
fi

# 替换赛季值
ssh root@$REMOTE_HOST "sed -i 's/^\(NSLG_SEASON\s*=\s*\)[0-9]\+/\1$NEW_SEASON/' $CONFIG_FILE"

# 替换剧本值
ssh root@$REMOTE_HOST "sed -i 's/^\(NSLG_SCENARIO\s*=\s*\)[0-9]\+/\1$NEW_SCENARIO/' $CONFIG_FILE"

# echo "配置更新完成:"
# echo "新赛季值: $NEW_SEASON"
# echo "新剧本值: $NEW_SCENARIO"

# 输出更新后目标服的赛季赛季剧本配置
echo "更新后配置如下:"
ssh "root@$REMOTE_HOST" "cat /data/app/etc/nslg_game.lua"
