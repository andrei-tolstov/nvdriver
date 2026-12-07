# nvdriver Cooling Fan RPM Plugin (`contrib/fan-rpm-plugin`)

Плагин отображения текущих оборотов системы охлаждения для `nvdriver` (`nvidia_rs.ko`), рассчитанный в том числе на пассивные серверные видеокарты без встроенного вентилятора (например, Tesla V100 / P100), охлаждаемые вентилятором материнской платы (через IPMI BMC — например Supermicro X9/X10/X11/X12 — или через Super-I/O `/sys/class/hwmon`).

## Как это работает

1. **Уровень драйвера (`nvidia_rs.ko` / `hwmon_adapter.c`):**
   - Экспортирует стандартные Linux `hwmon`-каналы `fan1_input` (RPM), `fan1_label` (`GPU Fan`) и `pwm1` (`0..255`).
   - На картах со встроенным тахометром (Pre-GSP) читает `NV_PMGR_TACH0` (`0x0000e728`).
   - На пассивных картах без встроенного вентилятора предоставляет записываемые (root `0644`) sysfs-атрибуты `ext_fan_rpm` и `ext_fan_pct` с настраиваемым TTL (`hwmon_ext_fan_ttl_ms`, по умолчанию `10000` мс). Если демон-источник останавливается, показания автоматически устаревают и возвращают `-ENODATA`.

2. **Плагин (`nvdriver_fan_rpm.py`):**
   - Поддерживает источники:
     - `ipmi` — чтение оборотов с материнской платы через `ipmitool sdr type Fan` (совместим с Supermicro IPMI BMC и `v100-fancontrol.service`).
     - `hwmon` — чтение оборотов с датчиков материнской платы `/sys/class/hwmon/hwmon*/fan*_input` (`nct6775`, `it87` и др.).
     - `nvdriver` — чтение уже опубликованных значений из `/sys/class/hwmon/hwmon*` (`name == nvdriver`).
     - `auto` — автоматический выбор (`hwmon` -> `ipmi` -> `nvdriver`).
   - Поддерживает цепочку приоритета датчиков (`--sensor FAN3,FAN1`): если основной датчик (например, `FAN3`) отдаёт `No Reading`, автоматически выбирается следующий живой датчик.

## Примеры использования

```bash
# Разовый вывод температуры/частот GPU и текущих оборотов вентилятора охлаждения
python3 contrib/fan-rpm-plugin/nvdriver_fan_rpm.py --once --all-fans

# Выбор конкретного датчика IPMI с fallback
python3 contrib/fan-rpm-plugin/nvdriver_fan_rpm.py --source ipmi --sensor FAN3,FAN1 --all-fans

# Живой мониторинг в терминале (обновление каждые 2 секунды)
python3 contrib/fan-rpm-plugin/nvdriver_fan_rpm.py --watch 2 --source ipmi --sensor FAN3,FAN1

# JSON-вывод (для Waybar / Polybar / Prometheus / скриптов)
python3 contrib/fan-rpm-plugin/nvdriver_fan_rpm.py --json --all-fans
```

## Установка systemd-сервиса (публикация в `lm-sensors` / `btop` / `nvtop`)

```bash
sudo install -m 0755 contrib/fan-rpm-plugin/nvdriver_fan_rpm.py /usr/local/bin/nvdriver_fan_rpm.py
sudo install -m 0644 contrib/fan-rpm-plugin/nvdriver-fan-rpm.service /etc/systemd/system/nvdriver-fan-rpm.service
sudo systemctl daemon-reload
sudo systemctl enable --now nvdriver-fan-rpm.service
```

После запуска демона `sensors` (а также `btop`, `nvtop`, `node_exporter`) будут отображать обороты вентилятора охлаждения прямо в блоке `nvdriver-pci-*` (`GPU Fan: 1650 RPM`).
