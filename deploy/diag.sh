#!/usr/bin/env bash
# Быстрая диагностика: что с сервером, памятью, связью с Telegram и ботами.
# Запуск: cd /opt/baksi && bash deploy/diag.sh   (вывод целиком прислать разработчику)
cd "$(dirname "$0")/.." || exit 1
SINCE="${1:-3h}"

echo "=== Контейнер ==="
docker compose ps
echo
echo "=== Память ==="
free -m
docker stats --no-stream --format 'table {{.Name}}\t{{.MemUsage}}\t{{.CPUPerc}}\t{{.PIDs}}'
dmesg -T 2>/dev/null | grep -iE "killed process|out of memory" | tail -3

echo
echo "=== Связь с Telegram с сервера (5 попыток) ==="
for i in 1 2 3 4 5; do
  curl -s -o /dev/null -m 15 -w "connect %{time_connect}s, всего %{time_total}s, код %{http_code}\n" \
    https://api.telegram.org/ || echo "НЕТ СВЯЗИ"
done

echo
echo "=== Связь с Telegram из контейнера ==="
docker compose exec -T baksi python - <<'PY'
import socket, time
for i in range(3):
    t = time.monotonic()
    try:
        socket.create_connection(("api.telegram.org", 443), timeout=10).close()
        print(f"ok {time.monotonic() - t:.2f}s")
    except OSError as e:
        print("НЕТ СВЯЗИ:", e)
PY

echo
echo "=== Процессы ботов в контейнере ==="
docker compose exec -T baksi python - <<'PY'
import os
for pid in sorted(int(p) for p in os.listdir("/proc") if p.isdigit()):
    try:
        cmd = open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\0", b" ").decode().strip()
        st = open(f"/proc/{pid}/stat").read().split(")")[1].split()[0]
        rss = next(l.split()[1] for l in open(f"/proc/{pid}/status") if l.startswith("VmRSS"))
        cwd = os.readlink(f"/proc/{pid}/cwd")
    except Exception:
        continue
    print(f"{pid:>6} {st} {int(rss)//1024:>4}MB  {cmd[:60]}  {cwd}")
PY

echo
echo "=== Перебои за $SINCE ==="
LOGS=$(docker compose logs --since "$SINCE" --no-color baksi 2>/dev/null)
echo "Нет связи с Telegram / таймауты: $(grep -cE 'Request timeout|Нет связи с Telegram|ClientConnector|Failed to fetch updates' <<<"$LOGS")"
echo "Платформа замирала:              $(grep -c 'Платформа не отвечала' <<<"$LOGS")"
echo "Перезапуски ботов из-за памяти:  $(grep -c 'лимита' <<<"$LOGS")"
grep -E 'Нет связи с Telegram|Связь с Telegram восстановилась|Платформа не отвечала|не остановилась|не запустилась|Traceback' <<<"$LOGS" | tail -20

echo
echo "=== Ошибки ботов клиентов (последние) ==="
for f in data/logs/*.log; do
  [ -f "$f" ] || continue
  n=$(grep -cE 'TelegramNetworkError|Request timeout|Failed to fetch' "$f")
  [ "$n" -gt 0 ] && echo "$(basename "$f"): сетевых ошибок $n, последняя: $(grep -E 'TelegramNetworkError|Request timeout|Failed to fetch' "$f" | tail -1 | cut -c1-19)"
done
echo
echo "=== Последние строки лога ==="
tail -n 25 <<<"$LOGS"
