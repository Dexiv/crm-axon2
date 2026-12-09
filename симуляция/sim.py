# -*- coding: utf-8 -*-
"""
Имитационная модель архитектур AXON-2.

Дискретно-событийная модель с явной очередью к процессорным ядрам.
Своя реализация, без внешних зависимостей кроме стандартной библиотеки.
Детерминирована по seed: один и тот же seed даёт один и тот же результат.

ЧТО МОДЕЛИРУЕТСЯ
----------------
Нагрузочный профиль взят из ТЗ, раздел 6.3.1:
  * 10 сессий сотрудников, каждая шлёт запрос раз в 5 с;
  * 70 % запросов читают данные, 30 % изменяют;
  * 10 активных диалогов, следующее сообщение через 3 с после завершения предыдущего;
  * прогрев 5 мин, зачётный прогон 15 мин;
  * целевой сервер: 4 виртуальных ядра (ТЗ 3.4.1).

Проверяемые требования (ТЗ 3.4.2):
  * не менее 95 % запросов CRM завершаются за 2 с;
  * обработка сообщения ассистентом ограничена 60 с.

ЧЕСТНАЯ ОГОВОРКА
----------------
Длительности этапов — ДОПУЩЕНИЯ, а не измерения. Абсолютные числа смысла не имеют.
Смысл имеет сравнение: какая архитектура деградирует раньше при росте нагрузки.
После гейта 30 % параметры заменяются замерами с реального стенда, и модель
пересчитывается — тогда её выводы становятся количественными.
"""

import csv
import heapq
import math
import os
import random
from collections import deque

# ───────────────────────── параметры модели ─────────────────────────

CORES_TOTAL = 4.0          # ТЗ 3.4.1
WARMUP_S = 5 * 60          # ТЗ 6.3.1
RUN_S = 15 * 60            # ТЗ 6.3.1
STAFF_SESSIONS = 10
STAFF_PERIOD_S = 5.0
WRITE_SHARE = 0.30
DIALOGS = 10
DIALOG_GAP_S = 3.0
CRM_SLA_S = 2.0            # ТЗ 3.4.2
TURN_DEADLINE_S = 60.0     # ТЗ 3.4.2

# Стоимость этапов: (процессорное время, с) и (ожидание без процессора, с).
COST = {
    "crm_read":      (0.008, 0.006),
    "crm_write":     (0.012, 0.012),
    "context_build": (0.020, 0.025),
    "tools_local":   (0.015, 0.120),   # вызов адаптера внутри процесса
    "verify":        (0.025, 0.000),   # группы правил G1–G5
    "send":          (0.008, 0.010),
}
NET_HOP = (0.003, 0.005)               # сериализация + сеть на один переход
ES_WRITE_FACTOR = 1.4                  # удорожание записи при event sourcing
ES_EXTRA_DB = 0.004                    # дозапись события

LLM_MEDIAN_S = 3.5                     # медиана ответа модели
LLM_SIGMA = 0.75                       # лог-нормальное распределение
LLM_MAX_S = 45.0                       # обрезка хвоста
P_CORRECTION = 0.18                    # доля ответов, требующих исправления
MAX_CORRECTIONS = 2                    # ТЗ 3.2.5

# Всплеск: клиент пишет несколько сообщений подряд, не дожидаясь ответа.
# На этом режиме видна разница между последовательной обработкой диалога
# (актор) и параллельным запуском ходов по одному диалогу.
# Распределение числа сообщений в одной пачке: 65 % — одно, 25 % — два, 10 % — три.
BURST_GAP_S = 0.6


# ───────────────────────── ядро имитатора ─────────────────────────

class CpuPool:
    """Пул ядер с общей очередью. Обслуживание без вытеснения."""

    def __init__(self, sim, cores, name):
        self.sim = sim
        self.capacity = cores
        self.free = cores
        self.queue = deque()
        self.name = name
        self.busy_integral = 0.0
        self._last_t = 0.0

    def _tick(self):
        self.busy_integral += (self.capacity - self.free) * (self.sim.now - self._last_t)
        self._last_t = self.sim.now

    def request(self, job, duration):
        self._tick()
        job.cpu_wait_start = self.sim.now
        self.queue.append((job, duration))
        self._dispatch()

    def _dispatch(self):
        while self.queue and self.free >= 1.0:
            job, duration = self.queue.popleft()
            self.free -= 1.0
            job.cpu_wait_total += self.sim.now - job.cpu_wait_start
            self.sim.schedule(duration, self._release, (job,))

    def _release(self, job):
        self._tick()
        self.free += 1.0
        self._dispatch()
        job.advance()

    def utilization(self, horizon):
        self._tick()
        return self.busy_integral / (self.capacity * horizon) if horizon > 0 else 0.0


class Sim:
    def __init__(self, seed):
        self.now = 0.0
        self._heap = []
        self._seq = 0
        self.rng = random.Random(seed)

    def schedule(self, delay, fn, args=()):
        self._seq += 1
        heapq.heappush(self._heap, (self.now + delay, self._seq, fn, args))

    def run(self, until):
        while self._heap:
            t, _, fn, args = heapq.heappop(self._heap)
            if t > until:
                break
            self.now = t
            fn(*args)
        self.now = until


class Job:
    """Задание с последовательностью этапов. Этап: ('cpu'|'wait', длительность, пул)."""

    __slots__ = ("sim", "kind", "stages", "idx", "t0", "cpu_wait_total",
                 "cpu_wait_start", "on_done", "meta")

    def __init__(self, sim, kind, stages, on_done=None, meta=None):
        self.sim = sim
        self.kind = kind
        self.stages = stages
        self.idx = -1
        self.t0 = sim.now
        self.cpu_wait_total = 0.0
        self.cpu_wait_start = 0.0
        self.on_done = on_done
        self.meta = meta or {}

    def advance(self):
        self.idx += 1
        if self.idx >= len(self.stages):
            if self.on_done:
                self.on_done(self)
            return
        kind, duration, pool = self.stages[self.idx]
        if duration <= 0:
            self.advance()
        elif kind == "cpu":
            pool.request(self, duration)
        else:
            self.sim.schedule(duration, lambda j=self: j.advance())


# ───────────────────────── описание архитектур ─────────────────────────

class Arch:
    """
    Конфигурация архитектуры.

    split_pools  — ассистент исполняется в отдельном пуле ядер (отдельный сервис);
    crm_cores    — доля ядер, отданная CRM при разделении;
    adapter_http — адаптеры вызываются по сети, а не в процессе;
    actor        — ходы одного диалога строго последовательны;
    event_source — запись идёт в журнал событий (дороже, но даёт историю и повтор);
    assistant_hops — переходов по сети, когда ассистент пишет результат в CRM.
    """

    def __init__(self, name, split_pools=False, crm_cores=2.5, adapter_http=False,
                 actor=False, event_source=False, note=""):
        self.name = name
        self.split_pools = split_pools
        self.crm_cores = crm_cores
        self.adapter_http = adapter_http
        self.actor = actor
        self.event_source = event_source
        self.note = note


ARCHS = [
    Arch("А  монолит",
         note="адаптеры в процессе, общий пул ядер"),
    Arch("Б  ассистент отдельно", split_pools=True, crm_cores=2.5,
         note="два контейнера, CRM 2.5 ядра / ассистент 1.5"),
    Arch("Б' перекос в ассистента", split_pools=True, crm_cores=1.5,
         note="то же, но CRM 1.5 ядра / ассистент 2.5"),
    Arch("В  адаптеры по сети", adapter_http=True,
         note="предметные адаптеры — внешние сервисы"),
    Arch("А+актор", actor=True,
         note="монолит, ходы диалога строго последовательны"),
    Arch("А+event sourcing", event_source=True,
         note="монолит, запись через журнал событий"),
    Arch("Б+актор+ES", split_pools=True, crm_cores=2.5, actor=True, event_source=True,
         note="всё вместе"),
]


# ───────────────────────── модель прогона ─────────────────────────

def lognormal_llm(rng):
    v = math.exp(rng.gauss(math.log(LLM_MEDIAN_S), LLM_SIGMA))
    return min(v, LLM_MAX_S)


class Run:
    def __init__(self, arch, seed, load_factor=1.0, warmup=WARMUP_S, run_s=RUN_S,
                 burst=False):
        self.arch = arch
        self.load = load_factor
        self.warmup = warmup
        self.run_s = run_s
        self.burst = burst
        self.sim = Sim(seed)
        if arch.split_pools:
            self.cpu_crm = CpuPool(self.sim, arch.crm_cores, "crm")
            self.cpu_asst = CpuPool(self.sim, CORES_TOTAL - arch.crm_cores, "asst")
        else:
            self.cpu_crm = CpuPool(self.sim, CORES_TOTAL, "shared")
            self.cpu_asst = self.cpu_crm
        self.crm_lat = []
        self.turn_lat = []
        self.turn_timeouts = 0
        self.turns_done = 0
        self.raced_turns = 0   # ходы, запущенные при уже идущем ходе того же диалога
        self.dialog_busy = {i: False for i in range(int(DIALOGS * load_factor))}
        self.dialog_pending = {i: 0 for i in self.dialog_busy}
        self.dialog_outstanding = {i: 0 for i in self.dialog_busy}

    # — рабочая нагрузка сотрудников —

    def staff_tick(self, session_id):
        if self.sim.now > self.warmup + self.run_s:
            return
        is_write = self.sim.rng.random() < WRITE_SHARE
        cpu, wait = COST["crm_write" if is_write else "crm_read"]
        if is_write and self.arch.event_source:
            cpu *= ES_WRITE_FACTOR
            wait += ES_EXTRA_DB
        job = Job(self.sim, "crm",
                  [("cpu", cpu, self.cpu_crm), ("wait", wait, None)],
                  on_done=self.crm_done)
        job.advance()
        self.sim.schedule(STAFF_PERIOD_S, self.staff_tick, (session_id,))

    def crm_done(self, job):
        if job.t0 >= self.warmup:
            self.crm_lat.append(self.sim.now - job.t0)

    # — ходы ассистента —

    def turn_stages(self):
        a = self.arch
        pool = self.cpu_asst
        st = []
        cpu, wait = COST["context_build"]
        if a.event_source:
            wait += ES_EXTRA_DB
        st.append(("cpu", cpu, pool))
        st.append(("wait", wait, None))
        st.append(("wait", lognormal_llm(self.sim.rng), None))          # вызов модели
        cpu, wait = COST["tools_local"]
        if a.adapter_http:
            cpu += NET_HOP[0] * 2
            wait += NET_HOP[1] * 2
        st.append(("cpu", cpu, pool))
        st.append(("wait", wait, None))
        cpu, _ = COST["verify"]
        st.append(("cpu", cpu, pool))
        attempts = 0
        while attempts < MAX_CORRECTIONS and self.sim.rng.random() < P_CORRECTION:
            attempts += 1
            st.append(("wait", lognormal_llm(self.sim.rng), None))
            st.append(("cpu", cpu, pool))
        cpu, wait = COST["send"]
        if a.event_source:
            cpu *= ES_WRITE_FACTOR
            wait += ES_EXTRA_DB
        if a.split_pools:                                                # запись в CRM по сети
            cpu += NET_HOP[0]
            wait += NET_HOP[1]
        st.append(("cpu", cpu, pool))
        st.append(("wait", wait, None))
        return st

    def client_activity(self, dialog_id):
        """Клиент пишет пачку из одного-трёх сообщений."""
        if self.sim.now > self.warmup + self.run_s:
            return
        n = 1
        if self.burst:
            r = self.sim.rng.random()
            n = 1 if r < 0.65 else (2 if r < 0.90 else 3)
        for i in range(n):
            self.sim.schedule(i * BURST_GAP_S, self.dialog_tick, (dialog_id,))

    def dialog_tick(self, dialog_id):
        if self.sim.now > self.warmup + self.run_s:
            return
        if self.arch.actor and self.dialog_busy[dialog_id]:
            self.dialog_pending[dialog_id] += 1
            return
        self.dialog_busy[dialog_id] = True
        self.dialog_outstanding[dialog_id] += 1
        raced = self.dialog_outstanding[dialog_id] > 1
        job = Job(self.sim, "turn", self.turn_stages(),
                  on_done=self.turn_done,
                  meta={"dialog": dialog_id, "raced": raced})
        job.advance()

    def turn_done(self, job):
        d = job.meta["dialog"]
        self.dialog_busy[d] = False
        self.dialog_outstanding[d] -= 1
        dur = self.sim.now - job.t0
        if job.t0 >= self.warmup:
            self.turns_done += 1
            self.turn_lat.append(dur)
            if dur > TURN_DEADLINE_S:
                self.turn_timeouts += 1
            if job.meta.get("raced"):
                self.raced_turns += 1
        if self.arch.actor and self.dialog_pending[d] > 0:
            self.dialog_pending[d] -= 1
            self.sim.schedule(0.0, self.dialog_tick, (d,))
        elif self.dialog_outstanding[d] == 0:
            # новая пачка только после того, как диалог полностью отработал
            self.sim.schedule(DIALOG_GAP_S, self.client_activity, (d,))

    # — запуск —

    def execute(self):
        for s in range(int(STAFF_SESSIONS * self.load)):
            self.sim.schedule(self.sim.rng.uniform(0, STAFF_PERIOD_S), self.staff_tick, (s,))
        for d in self.dialog_busy:
            self.sim.schedule(self.sim.rng.uniform(0, DIALOG_GAP_S), self.client_activity, (d,))
        self.sim.run(self.warmup + self.run_s)
        return self.report()

    def report(self):
        def pct(xs, p):
            if not xs:
                return float("nan")
            s = sorted(xs)
            k = min(len(s) - 1, int(math.ceil(p / 100.0 * len(s))) - 1)
            return s[max(k, 0)]

        horizon = self.warmup + self.run_s
        crm_ok = sum(1 for x in self.crm_lat if x <= CRM_SLA_S)
        return {
            "arch": self.arch.name,
            "load": self.load,
            "crm_n": len(self.crm_lat),
            "crm_p50": pct(self.crm_lat, 50),
            "crm_p95": pct(self.crm_lat, 95),
            "crm_p99": pct(self.crm_lat, 99),
            "crm_sla_share": crm_ok / len(self.crm_lat) if self.crm_lat else float("nan"),
            "turn_n": self.turns_done,
            "turn_p50": pct(self.turn_lat, 50),
            "turn_p95": pct(self.turn_lat, 95),
            "turn_timeout_share": self.turn_timeouts / self.turns_done if self.turns_done else 0.0,
            "raced_share": self.raced_turns / self.turns_done if self.turns_done else 0.0,
            "cpu_crm": self.cpu_crm.utilization(horizon),
            "cpu_asst": self.cpu_asst.utilization(horizon) if self.arch.split_pools else float("nan"),
        }


def aggregate(arch, load, reps=5, **kw):
    """Медиана показателей по нескольким прогонам с разными seed."""
    runs = [Run(arch, seed=20261209 + i, load_factor=load, **kw).execute()
            for i in range(reps)]
    agg = {"arch": arch.name, "load": load, "note": arch.note}
    for key in ("crm_p95", "crm_sla_share", "turn_p95", "turn_timeout_share",
                "raced_share", "cpu_crm", "cpu_asst", "crm_n", "turn_n"):
        vals = sorted(r[key] for r in runs if not math.isnan(r[key]))
        agg[key] = vals[len(vals) // 2] if vals else float("nan")
    return agg


def passes(agg):
    """Требования ТЗ 3.4.2: 95 % запросов CRM за 2 с, ход ассистента не дольше 60 с."""
    return agg["crm_sla_share"] >= 0.95 and agg["turn_timeout_share"] <= 0.01


def saturation_point(arch, lo=1.0, hi=400.0, steps=8):
    """Наибольшая кратность нагрузки, при которой требования ещё выполняются."""
    short = {"warmup": 60.0, "run_s": 240.0}
    if not passes(aggregate(arch, lo, reps=3, **short)):
        return 0.0
    if passes(aggregate(arch, hi, reps=3, **short)):
        return hi
    for _ in range(steps):
        mid = (lo + hi) / 2.0
        if passes(aggregate(arch, mid, reps=3, **short)):
            lo = mid
        else:
            hi = mid
    return lo


def main():
    out_dir = os.path.dirname(os.path.abspath(__file__))
    rows = []

    print("=== 1. Нагрузка из ТЗ 6.3.1 (10 сотрудников, 10 диалогов) ===")
    print("%-22s %9s %8s %9s %8s %8s" %
          ("архитектура", "CRM p95", "<=2 с", "ход p95", ">60 с", "CPU"))
    for arch in ARCHS:
        r = aggregate(arch, 1.0)
        rows.append(dict(r, режим="ТЗ"))
        cpu = r["cpu_crm"] * 100
        extra = "" if math.isnan(r["cpu_asst"]) else " / %.0f%%" % (r["cpu_asst"] * 100)
        print("%-22s %8.3fс %7.1f%% %8.1fс %7.1f%% %6.0f%%%s" % (
            r["arch"], r["crm_p95"], r["crm_sla_share"] * 100,
            r["turn_p95"], r["turn_timeout_share"] * 100, cpu, extra))

    print("\n=== 2. Точка насыщения: во сколько раз можно превысить нагрузку ТЗ ===")
    print("%-22s %10s   %s" % ("архитектура", "запас", "примечание"))
    for arch in ARCHS:
        k = saturation_point(arch)
        rows.append({"arch": arch.name, "load": k, "note": arch.note, "режим": "насыщение"})
        print("%-22s   x%-8.0f %s" % (arch.name, k, arch.note))

    print("\n=== 3. Всплески: клиент пишет 1–3 сообщения подряд ===")
    print("%-22s %9s %9s %12s %8s" %
          ("архитектура", "ход p95", ">60 с", "ходов в гонке", "ходов"))
    for arch in ARCHS:
        r = aggregate(arch, 1.0, burst=True)
        rows.append(dict(r, режим="всплески"))
        print("%-22s %8.1fс %8.1f%% %11.1f%% %8d" % (
            r["arch"], r["turn_p95"], r["turn_timeout_share"] * 100,
            r["raced_share"] * 100, r["turn_n"]))

    path = os.path.join(out_dir, "результаты.csv")
    keys = ["режим", "arch", "load", "crm_p95", "crm_sla_share", "turn_p95",
            "turn_timeout_share", "raced_share", "cpu_crm", "cpu_asst",
            "crm_n", "turn_n", "note"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=keys, delimiter=";", extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print("\nCSV: %s" % path)


if __name__ == "__main__":
    main()
