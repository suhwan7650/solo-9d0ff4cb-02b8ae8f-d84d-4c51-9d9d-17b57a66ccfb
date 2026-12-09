/*
 * elf_sampler.c - Linux ELF sample: timer-driven chamber temperature sampler
 * with gear/interval switching and missed-beat accounting.
 *
 * Build (see Makefile):
 *   gcc -std=c11 -O2 -Wall -Wextra -Wpedantic -D_GNU_SOURCE \
 *       -o bin/elf-sampler elf/elf_sampler.c
 *
 * Modes:
 *   ./bin/elf-sampler                 # standalone canonical scenario demo
 *                                     # (real timerfd timers drive sampling;
 *                                     #  the pause/shift/resume script is
 *                                     #  synchronized to observed beat state)
 *   ./bin/elf-sampler --demo          # same as default
 *   ./bin/elf-sampler --drive URL     # timer-paced HTTP driver for the
 *                                     # diagnostic API, e.g.
 *                                     #   ./bin/elf-sampler --drive http://127.0.0.1:8080
 *
 * The standalone demo reproduces exactly the acceptance scenario from the
 * task: old gear backlogs beats 2 and 3, then the interval is switched; the
 * new gear has exactly one due beat at resume; the report must show
 * old gear missed [2,3] and new gear sampled beat 1.
 *
 * All timing comes from CLOCK_MONOTONIC and the Linux timerfd API
 * (timerfd_create/timerfd_settime + poll/read), i.e. real kernel timers,
 * not a busy loop or a simulated clock.
 */

#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netdb.h>
#include <netinet/in.h>
#include <poll.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/timerfd.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

/* ----------------------------------------------------------------------- */
/* Timing helpers                                                           */
/* ----------------------------------------------------------------------- */

static int64_t now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000000000LL + ts.tv_nsec;
}

static double ms_from_ns(int64_t ns) { return (double)ns / 1.0e6; }

static int tfd_create_timer(void) {
    int fd = timerfd_create(CLOCK_MONOTONIC, TFD_CLOEXEC);
    if (fd < 0) {
        perror("timerfd_create");
        return -1;
    }
    return fd;
}

/* Arm a timerfd. initial_ms <= 0 disarms it. period_ms == 0 => one-shot. */
static int tfd_arm(int fd, int64_t initial_ms, int64_t period_ms) {
    struct itimerspec its;
    memset(&its, 0, sizeof(its));
    if (initial_ms > 0) {
        its.it_value.tv_sec = (time_t)(initial_ms / 1000);
        its.it_value.tv_nsec = (long)((initial_ms % 1000) * 1000000LL);
        if (period_ms > 0) {
            its.it_interval.tv_sec = (time_t)(period_ms / 1000);
            its.it_interval.tv_nsec = (long)((period_ms % 1000) * 1000000LL);
        }
    }
    if (timerfd_settime(fd, 0, &its, NULL) != 0) {
        perror("timerfd_settime");
        return -1;
    }
    return 0;
}

/* Block until a one-shot timerfd fires; used by the HTTP driver pacing. */
static void timer_sleep_ms(int64_t ms) {
    int fd = tfd_create_timer();
    if (fd < 0) return;
    if (tfd_arm(fd, ms, 0) == 0) {
        uint64_t expirations = 0;
        ssize_t r = read(fd, &expirations, sizeof(expirations));
        (void)r;
    }
    close(fd);
}

/* ----------------------------------------------------------------------- */
/* Beat / gear accounting engine (same rules as service/engine.py)          */
/* ----------------------------------------------------------------------- */

enum beat_state { BEAT_PENDING = 0, BEAT_SAMPLED = 1, BEAT_MISSED = 2 };

#define MAX_BEATS 128
#define MAX_GEARS 8

typedef struct {
    int no;
    int64_t deadline_ns;
    int state;
    int64_t resolved_ns;
    double value_c;
    char reason[24];
} Beat;

typedef struct {
    int no;
    int64_t interval_ns;
    int64_t anchor_ns;
    int64_t closed_ns; /* 0 while the gear is active */
    int next_beat;
    Beat beats[MAX_BEATS];
    int beat_count;
} Gear;

typedef struct {
    Gear gears[MAX_GEARS];
    int gear_count;
    int current;
    int64_t t0_ns;
    int paused;
    int samples_taken;
} Engine;

typedef struct {
    int backlog_size;
    int sampled_beat;
    int missed_beats[MAX_BEATS];
    int missed_count;
} ResumeResult;

static Gear *engine_current(Engine *e) {
    if (e->current < 0 || e->current >= e->gear_count) return NULL;
    return &e->gears[e->current];
}

static int64_t gear_deadline(const Gear *g, int beat_no) {
    return g->anchor_ns + (int64_t)beat_no * g->interval_ns;
}

static int gear_due_count(const Gear *g, int64_t now) {
    if (now < g->anchor_ns) return 0;
    return (int)((now - g->anchor_ns) / g->interval_ns);
}

static Beat *gear_find_beat(Gear *g, int no) {
    for (int i = 0; i < g->beat_count; i++) {
        if (g->beats[i].no == no) return &g->beats[i];
    }
    return NULL;
}

static Beat *gear_ensure_beat(Gear *g, int no) {
    Beat *b = gear_find_beat(g, no);
    if (b) return b;
    if (g->beat_count >= MAX_BEATS) {
        fprintf(stderr, "[engine] beat table full for gear #%d\n", g->no);
        return NULL;
    }
    b = &g->beats[g->beat_count++];
    memset(b, 0, sizeof(*b));
    b->no = no;
    b->deadline_ns = gear_deadline(g, no);
    b->state = BEAT_PENDING;
    return b;
}

/* Deterministic simulated probe reading (no hardware required). */
static double read_temperature_c(int gear_no, int beat_no) {
    double pattern = (double)(((gear_no * 13 + beat_no * 29) % 11)) * 0.02 - 0.10;
    return 25.0 + pattern;
}

static void engine_start(Engine *e, int interval_ms) {
    memset(e, 0, sizeof(*e));
    e->current = 0;
    e->t0_ns = now_ns();
    e->gear_count = 1;
    Gear *g = &e->gears[0];
    g->no = 1;
    g->interval_ns = (int64_t)interval_ms * 1000000LL;
    g->anchor_ns = e->t0_ns;
    g->next_beat = 1;
    e->paused = 0;
}

/* One periodic timer expiry => one sample for the next beat. */
static void engine_tick(Engine *e, int64_t now) {
    Gear *g = engine_current(e);
    if (!g || e->paused) return;
    int n = g->next_beat;
    Beat *b = gear_ensure_beat(g, n);
    if (!b) return;
    b->state = BEAT_SAMPLED;
    b->resolved_ns = now;
    b->value_c = read_temperature_c(g->no, n);
    snprintf(b->reason, sizeof(b->reason), "timerfd");
    g->next_beat = n + 1;
    e->samples_taken++;
    printf("[timerfd] sample gear#%d beat#%d deadline=%.1fms actual=%.1fms value=%.2f C\n",
           g->no, n, ms_from_ns(b->deadline_ns - e->t0_ns),
           ms_from_ns(now - e->t0_ns), b->value_c);
}

static void engine_pause(Engine *e) {
    e->paused = 1;
    printf("[ctrl] PAUSE accepted at %.1fms - sampling suspended; beat schedule keeps accruing\n",
           ms_from_ns(now_ns() - e->t0_ns));
}

/* Shift acceptance: close the old gear, finalize due-unsampled beats missed,
 * then open a new gear anchored at the acceptance instant. */
static void engine_shift(Engine *e, int new_interval_ms, int64_t now) {
    Gear *old = engine_current(e);
    if (!old) return;
    int due_n = gear_due_count(old, now);
    int newly_missed = 0;
    for (int n = 1; n <= due_n; n++) {
        Beat *b = gear_ensure_beat(old, n);
        if (!b) continue;
        if (b->state == BEAT_PENDING) {
            b->state = BEAT_MISSED;
            b->resolved_ns = now;
            snprintf(b->reason, sizeof(b->reason), "gear_shift");
            newly_missed++;
        }
    }
    old->closed_ns = now;
    printf("[ctrl] SHIFT accepted at %.1fms: old gear#%d interval=%dms closed; "
           "due=%d newly-missed=%d; new interval=%dms (first beat +%dms)\n",
           ms_from_ns(now - e->t0_ns), old->no, (int)(old->interval_ns / 1000000LL),
           due_n, newly_missed, new_interval_ms, new_interval_ms);

    if (e->gear_count >= MAX_GEARS) {
        fprintf(stderr, "[engine] gear table full\n");
        return;
    }
    Gear *ng = &e->gears[e->gear_count++];
    memset(ng, 0, sizeof(*ng));
    ng->no = old->no + 1;
    ng->interval_ns = (int64_t)new_interval_ms * 1000000LL;
    ng->anchor_ns = now;
    ng->next_beat = 1;
    e->current = e->gear_count - 1;
}

/* Resume rule: one sample to the latest due beat; other backlog beats missed. */
static void engine_resume(Engine *e, int64_t now, ResumeResult *res) {
    memset(res, 0, sizeof(*res));
    Gear *g = engine_current(e);
    if (!g) return;
    int due_n = gear_due_count(g, now);
    int first = g->next_beat;
    if (due_n >= first) {
        res->backlog_size = due_n - first + 1;
        for (int n = first; n < due_n; n++) {
            Beat *b = gear_ensure_beat(g, n);
            if (b && b->state == BEAT_PENDING) {
                b->state = BEAT_MISSED;
                b->resolved_ns = now;
                snprintf(b->reason, sizeof(b->reason), "resume_backlog");
            }
            res->missed_beats[res->missed_count++] = n;
        }
        int latest = due_n;
        Beat *b = gear_ensure_beat(g, latest);
        if (b) {
            b->state = BEAT_SAMPLED;
            b->resolved_ns = now;
            b->value_c = read_temperature_c(g->no, latest);
            snprintf(b->reason, sizeof(b->reason), "resume_backlog_sample");
            e->samples_taken++;
            res->sampled_beat = latest;
            printf("[ctrl] RESUME at %.1fms: backlog=%d -> one sample on latest due beat#%d; "
                   "older missed=[", ms_from_ns(now - e->t0_ns), res->backlog_size, latest);
            for (int i = 0; i < res->missed_count; i++) printf("%d%s", res->missed_beats[i],
                                                               i + 1 < res->missed_count ? "," : "");
            printf("]\n");
        }
        g->next_beat = latest + 1;
    } else {
        printf("[ctrl] RESUME at %.1fms: no due backlog\n", ms_from_ns(now - e->t0_ns));
    }
    e->paused = 0;
}

/* ----------------------------------------------------------------------- */
/* Reporting / verification                                                 */
/* ----------------------------------------------------------------------- */

static void format_beat_list(const Gear *g, int state, char *out, size_t outsz) {
    size_t pos = 0;
    int first = 1;
    out[0] = '\0';
    for (int i = 0; i < g->beat_count; i++) {
        const Beat *b = &g->beats[i];
        if (b->state != state) continue;
        int written = snprintf(out + pos, outsz - pos, "%s%d", first ? "" : ",", b->no);
        if (written < 0 || (size_t)written >= outsz - pos) break;
        pos += (size_t)written;
        first = 0;
    }
}

static int gear_list_equals(const Gear *g, int state, const int *expected, int expected_n) {
    int actual[MAX_BEATS], actual_n = 0;
    for (int i = 0; i < g->beat_count; i++) {
        if (g->beats[i].state == state) actual[actual_n++] = g->beats[i].no;
    }
    if (actual_n != expected_n) return 0;
    for (int i = 0; i < expected_n; i++) {
        int found = 0;
        for (int j = 0; j < actual_n; j++) {
            if (actual[j] == expected[i]) { found = 1; break; }
        }
        if (!found) return 0;
    }
    return 1;
}

static void print_report(const Engine *e, int64_t now) {
    printf("\n==================== DIAGNOSTIC REPORT ====================\n");
    for (int i = 0; i < e->gear_count; i++) {
        const Gear *g = &e->gears[i];
        char sampled[256], pending[256], missed[256];
        format_beat_list(g, BEAT_SAMPLED, sampled, sizeof(sampled));
        format_beat_list(g, BEAT_PENDING, pending, sizeof(pending));
        format_beat_list(g, BEAT_MISSED, missed, sizeof(missed));
        printf("  gear #%d  interval=%dms  %s  anchor=%.1fms\n",
               g->no, (int)(g->interval_ns / 1000000LL),
               g->closed_ns ? "closed" : "active",
               ms_from_ns(g->anchor_ns - e->t0_ns));
        if (g->closed_ns)
            printf("         closed_at=%.1fms\n", ms_from_ns(g->closed_ns - e->t0_ns));
        printf("    sampled (实采): [%s]\n", sampled[0] ? sampled : "");
        printf("    pending (待采): [%s]\n", pending[0] ? pending : "");
        printf("    missed  (漏采): [%s]\n", missed[0] ? missed : "");
        for (int j = 0; j < g->beat_count; j++) {
            const Beat *b = &g->beats[j];
            const char *st = b->state == BEAT_SAMPLED ? "SAMPLED"
                           : b->state == BEAT_MISSED   ? "MISSED " : "PENDING";
            printf("      beat %3d  deadline=%8.1fms  %s  reason=%s\n",
                   b->no, ms_from_ns(b->deadline_ns - e->t0_ns), st,
                   b->reason[0] ? b->reason : "-");
        }
    }
    (void)now;
    printf("===========================================================\n\n");

    /* One-line JSON for machine consumers / checkers. */
    printf("REPORT_JSON {\"gears\":[");
    for (int i = 0; i < e->gear_count; i++) {
        const Gear *g = &e->gears[i];
        char s[256], p[256], m[256];
        format_beat_list(g, BEAT_SAMPLED, s, sizeof(s));
        format_beat_list(g, BEAT_PENDING, p, sizeof(p));
        format_beat_list(g, BEAT_MISSED, m, sizeof(m));
        printf("%s{\"gear\":%d,\"interval_ms\":%d,\"sampled\":[%s],\"pending\":[%s],\"missed\":[%s]}",
               i ? "," : "", g->no, (int)(g->interval_ns / 1000000LL), s, p, m);
    }
    printf("]}\n");
}

static int verify_canonical(const Engine *e) {
    int old_missed_expected[] = {2, 3};
    int old_sampled_expected[] = {1};
    int new_sampled_expected[] = {1};
    int ok = 1;
    if (e->gear_count != 2) {
        printf("ASSERT FAIL: expected 2 gears, got %d\n", e->gear_count);
        ok = 0;
    } else {
        const Gear *old = &e->gears[0];
        const Gear *neu = &e->gears[1];
        if (!gear_list_equals(old, BEAT_MISSED, old_missed_expected, 2)) {
            printf("ASSERT FAIL: old gear missed must be [2,3]\n"); ok = 0;
        } else {
            printf("ASSERT PASS: old gear missed == [2,3]\n");
        }
        if (!gear_list_equals(old, BEAT_SAMPLED, old_sampled_expected, 1)) {
            printf("ASSERT FAIL: old gear sampled must be [1]\n"); ok = 0;
        } else {
            printf("ASSERT PASS: old gear sampled == [1]\n");
        }
        if (!gear_list_equals(neu, BEAT_SAMPLED, new_sampled_expected, 1)) {
            printf("ASSERT FAIL: new gear sampled must be [1]\n"); ok = 0;
        } else {
            printf("ASSERT PASS: new gear sampled == [1]\n");
        }
        if (!gear_list_equals(neu, BEAT_MISSED, (int[]){0}, 0)) {
            printf("ASSERT FAIL: new gear missed must be []\n"); ok = 0;
        } else {
            printf("ASSERT PASS: new gear missed == []\n");
        }
    }
    printf("RESULT: %s\n", ok ? "PASS" : "FAIL");
    return ok ? 0 : 1;
}

/* ----------------------------------------------------------------------- */
/* Standalone timerfd-driven canonical scenario                             */
/* ----------------------------------------------------------------------- */

/* Intervals are deliberately generous so scheduling noise cannot cross a
 * beat boundary inside the synchronization windows. The orchestration timer
 * ticks every SCRIPT_TICK_MS and advances the script only when the required
 * beat state is actually observed (condition synchronization, like the
 * Python e2e verifier), rather than relying on fixed delays. */
#define DEMO_OLD_INTERVAL_MS   700
#define DEMO_NEW_INTERVAL_MS   800
#define SCRIPT_TICK_MS          20

enum script_stage {
    STAGE_WAIT_OLD_BEAT1 = 0, /* old gear timer must sample beat 1 */
    STAGE_WAIT_OLD_BACKLOG,   /* paused: old due count reaches 3 (beats 2,3) */
    STAGE_WAIT_NEW_BEAT1_DUE, /* shifted+paused: new gear has exactly 1 due */
    STAGE_DONE
};

static int run_demo(void) {
    printf("elf-sampler: Linux CLOCK_MONOTONIC timerfd-driven sampling sample (C11)\n");
    printf("scenario: old interval=%dms, new interval=%dms; script synchronized to beat state\n",
           DEMO_OLD_INTERVAL_MS, DEMO_NEW_INTERVAL_MS);

    Engine eng;
    engine_start(&eng, DEMO_OLD_INTERVAL_MS);

    int sample_fd = tfd_create_timer(); /* periodic per-gear sampling timer */
    int script_fd = tfd_create_timer(); /* fast orchestration tick */
    if (sample_fd < 0 || script_fd < 0) return 2;

    if (tfd_arm(sample_fd, DEMO_OLD_INTERVAL_MS, DEMO_OLD_INTERVAL_MS) != 0) return 2;
    if (tfd_arm(script_fd, SCRIPT_TICK_MS, SCRIPT_TICK_MS) != 0) return 2;

    enum script_stage stage = STAGE_WAIT_OLD_BEAT1;
    int exit_code = 1;

    for (;;) {
        struct pollfd fds[2];
        fds[0].fd = sample_fd; fds[0].events = POLLIN; fds[0].revents = 0;
        fds[1].fd = script_fd; fds[1].events = POLLIN; fds[1].revents = 0;

        int pr = poll(fds, 2, -1);
        if (pr < 0) {
            if (errno == EINTR) continue;
            perror("poll");
            return 2;
        }

        /* Real interval timer expiry -> one sample per beat. */
        if (fds[0].revents & POLLIN) {
            uint64_t expirations = 0;
            ssize_t r = read(sample_fd, &expirations, sizeof(expirations));
            if (r == (ssize_t)sizeof(expirations)) {
                for (uint64_t i = 0; i < expirations; i++) {
                    engine_tick(&eng, now_ns());
                }
            }
        }

        /* Orchestration tick: advance the script on observed conditions. */
        if (fds[1].revents & POLLIN) {
            uint64_t expirations = 0;
            (void)read(script_fd, &expirations, sizeof(expirations));
            int64_t now = now_ns();

            if (stage == STAGE_WAIT_OLD_BEAT1) {
                Gear *old = &eng.gears[0];
                Beat *b1 = gear_find_beat(old, 1);
                if (b1 && b1->state == BEAT_SAMPLED) {
                    engine_pause(&eng);
                    tfd_arm(sample_fd, 0, 0); /* suspend sampling timer */
                    stage = STAGE_WAIT_OLD_BACKLOG;
                }
            } else if (stage == STAGE_WAIT_OLD_BACKLOG) {
                Gear *old = &eng.gears[0];
                int due_n = gear_due_count(old, now);
                if (due_n >= 3) {
                    if (due_n > 3) {
                        printf("[script] timing stall: old due count=%d at shift "
                               "(wanted exactly 3); result may differ under load\n", due_n);
                    }
                    engine_shift(&eng, DEMO_NEW_INTERVAL_MS, now);
                    /* Stay paused: the new gear clock accrues but no sample. */
                    stage = STAGE_WAIT_NEW_BEAT1_DUE;
                }
            } else if (stage == STAGE_WAIT_NEW_BEAT1_DUE) {
                Gear *neu = engine_current(&eng);
                int due_n = gear_due_count(neu, now);
                if (due_n >= 1) {
                    if (due_n > 1) {
                        printf("[script] timing stall: new due count=%d at resume "
                               "(wanted exactly 1); result may differ under load\n", due_n);
                    }
                    ResumeResult res;
                    engine_resume(&eng, now, &res);
                    print_report(&eng, now);
                    exit_code = verify_canonical(&eng);
                    stage = STAGE_DONE;
                    break;
                }
            }
        }
    }

    close(sample_fd);
    close(script_fd);
    printf("elf-sampler: done (samples taken this process: %d)\n", eng.samples_taken);
    return exit_code;
}

/* ----------------------------------------------------------------------- */
/* Minimal HTTP/1.1 client used by --drive                                  */
/* ----------------------------------------------------------------------- */

typedef struct {
    char *data;
    size_t len;
    size_t cap;
} Buffer;

static int buffer_append(Buffer *b, const void *data, size_t n) {
    if (b->len + n + 1 > b->cap) {
        size_t cap = b->cap ? b->cap * 2 : 4096;
        while (cap < b->len + n + 1) cap *= 2;
        char *p = realloc(b->data, cap);
        if (!p) return -1;
        b->data = p;
        b->cap = cap;
    }
    memcpy(b->data + b->len, data, n);
    b->len += n;
    b->data[b->len] = '\0';
    return 0;
}

/* Perform an HTTP request to base_url (e.g. http://host:8080) + path.
 * Response body is returned in out (NUL-terminated). Returns 0 on transport
 * success; *status_out gets the HTTP status code (or 0). */
static int http_request(const char *base_url, const char *path,
                         const char *method, const char *body,
                         int *status_out, Buffer *out) {
    *status_out = 0;
    const char *p = strstr(base_url, "://");
    if (!p) { fprintf(stderr, "bad URL (need http://): %s\n", base_url); return -1; }
    p += 3;
    const char *slash = strchr(p, '/');
    size_t hostport_len = slash ? (size_t)(slash - p) : strlen(p);
    char hostport[256];
    if (hostport_len >= sizeof(hostport)) return -1;
    memcpy(hostport, p, hostport_len);
    hostport[hostport_len] = '\0';

    /* Optional path prefix embedded in the base URL (usually empty). */
    char base_prefix[256] = "";
    if (slash) {
        size_t plen = strlen(slash);
        if (plen >= sizeof(base_prefix)) plen = sizeof(base_prefix) - 1;
        memcpy(base_prefix, slash, plen);
        base_prefix[plen] = '\0';
        size_t bl = strlen(base_prefix);
        while (bl > 1 && base_prefix[bl - 1] == '/') base_prefix[--bl] = '\0';
    }

    char host[256] = "", port[16] = "80";
    char *colon = strchr(hostport, ':');
    if (colon) {
        size_t hl = (size_t)(colon - hostport);
        if (hl >= sizeof(host)) hl = sizeof(host) - 1;
        memcpy(host, hostport, hl); host[hl] = '\0';
        snprintf(port, sizeof(port), "%s", colon + 1);
    } else {
        snprintf(host, sizeof(host), "%s", hostport);
    }
    if (!path || path[0] != '/') {
        fprintf(stderr, "bad request path (must start with '/'): %s\n", path ? path : "(null)");
        return -1;
    }
    char req_path[512];
    snprintf(req_path, sizeof(req_path), "%s%s", base_prefix, path);

    struct addrinfo hints, *res = NULL;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    int gai = getaddrinfo(host, port, &hints, &res);
    if (gai != 0) {
        fprintf(stderr, "getaddrinfo(%s:%s): %s\n", host, port, gai_strerror(gai));
        return -1;
    }

    int fd = -1;
    for (struct addrinfo *ai = res; ai; ai = ai->ai_next) {
        fd = socket(ai->ai_family, ai->ai_socktype, ai->ai_protocol);
        if (fd < 0) continue;
        if (connect(fd, ai->ai_addr, ai->ai_addrlen) == 0) break;
        close(fd); fd = -1;
    }
    freeaddrinfo(res);
    if (fd < 0) { perror("connect"); return -1; }

    char header[1024];
    int hlen = snprintf(header, sizeof(header),
                        "%s %s HTTP/1.1\r\n"
                        "Host: %s\r\n"
                        "Connection: close\r\n"
                        "Accept: application/json\r\n",
                        method, req_path, hostport);
    if (body) {
        hlen += snprintf(header + hlen, sizeof(header) - (size_t)hlen,
                         "Content-Type: application/json\r\n"
                         "Content-Length: %zu\r\n", strlen(body));
    }
    hlen += snprintf(header + hlen, sizeof(header) - (size_t)hlen, "\r\n");

    if (send(fd, header, (size_t)hlen, 0) != hlen) { perror("send header"); close(fd); return -1; }
    if (body && body[0]) {
        size_t blen = strlen(body);
        if (send(fd, body, blen, 0) != (ssize_t)blen) { perror("send body"); close(fd); return -1; }
    }

    Buffer raw = {0};
    char chunk[4096];
    ssize_t r;
    while ((r = recv(fd, chunk, sizeof(chunk), 0)) > 0) {
        if (buffer_append(&raw, chunk, (size_t)r) != 0) { free(raw.data); close(fd); return -1; }
    }
    close(fd);

    if (raw.len == 0) { free(raw.data); return -1; }
    raw.data[raw.len] = '\0';
    sscanf(raw.data, "HTTP/1.%*d %d", status_out);

    char *sep = strstr(raw.data, "\r\n\r\n");
    if (!sep) {
        buffer_append(out, raw.data, raw.len);
    } else {
        const char *b = sep + 4;
        buffer_append(out, b, strlen(b));
    }
    free(raw.data);
    return 0;
}

static int http_post_json(const char *base, const char *path, const char *json, int *status) {
    Buffer resp = {0};
    int rc = http_request(base, path, "POST", json, status, &resp);
    if (rc == 0) {
        printf("[drive] POST %s -> HTTP %d (%zu bytes)\n", path, *status, resp.len);
    } else {
        printf("[drive] POST %s transport failed\n", path);
    }
    free(resp.data);
    return rc;
}

/* Extract the compact-JSON object for the gear whose first key is "gear":N. */
static char *extract_gear_object(const char *json, int gear_no) {
    char needle[32];
    snprintf(needle, sizeof(needle), "{\"gear\":%d,", gear_no);
    const char *start = strstr(json, needle);
    if (!start) {
        snprintf(needle, sizeof(needle), "\"gear\":%d", gear_no);
        const char *p = strstr(json, needle);
        if (!p) return NULL;
        start = p;
        while (start > json && *start != '{') start--;
        if (*start != '{') return NULL;
    }
    int depth = 0;
    int in_string = 0;
    const char *p = start;
    for (; *p; p++) {
        char c = *p;
        if (in_string) {
            if (c == '\\') { p++; continue; }
            if (c == '"') in_string = 0;
            continue;
        }
        if (c == '"') in_string = 1;
        else if (c == '{') depth++;
        else if (c == '}') {
            depth--;
            if (depth == 0) {
                size_t len = (size_t)(p - start) + 1;
                char *out = malloc(len + 1);
                if (!out) return NULL;
                memcpy(out, start, len);
                out[len] = '\0';
                return out;
            }
        }
    }
    return NULL;
}

static int json_has(const char *json, const char *needle) {
    return strstr(json, needle) != NULL;
}

/* Poll the compact report until gear `gear_no`'s block contains `needle`.
 * Polling is paced by a one-shot timerfd (real timer). Returns 0 on match. */
static int drive_wait_gear_contains(const char *base, int gear_no,
                                    const char *needle, int timeout_ms) {
    int64_t deadline = now_ns() + (int64_t)timeout_ms * 1000000LL;
    int attempt = 0;
    while (now_ns() < deadline) {
        attempt++;
        Buffer rep = {0};
        int st = 0;
        if (http_request(base, "/api/report?compact=1", "GET", NULL, &st, &rep) == 0 && st == 200) {
            char *g = extract_gear_object(rep.data, gear_no);
            if (g) {
                int hit = json_has(g, needle);
                free(g);
                free(rep.data);
                if (hit) {
                    printf("[drive] gear#%d condition %s reached after %d poll(s)\n",
                           gear_no, needle, attempt);
                    return 0;
                }
            } else {
                free(rep.data);
            }
        } else {
            free(rep.data);
        }
        timer_sleep_ms(120);
    }
    printf("[drive] timeout waiting for gear#%d %s\n", gear_no, needle);
    return -1;
}

static int run_drive(const char *base_url) {
    printf("elf-sampler DRIVE mode -> %s (timerfd-paced, condition-synchronized)\n", base_url);

    int status = 0;
    for (int i = 0; i < 50; i++) {
        Buffer health = {0};
        if (http_request(base_url, "/api/health", "GET", NULL, &status, &health) == 0 && status == 200) {
            printf("[drive] API healthy after %d timer ticks\n", i);
            free(health.data);
            break;
        }
        free(health.data);
        timer_sleep_ms(200);
        if (i == 49) {
            fprintf(stderr, "[drive] API not reachable at %s\n", base_url);
            return 2;
        }
    }

    /* Generous intervals + condition polling keep the script robust. */
    if (http_post_json(base_url, "/api/sampling/start",
                       "{\"interval_ms\":700}", &status) != 0 || status >= 300) return 2;
    if (drive_wait_gear_contains(base_url, 1, "\"sampled\":[1]", 5000) != 0) return 2;

    if (http_post_json(base_url, "/api/pause", "{}", &status) != 0 || status >= 300) return 2;
    if (drive_wait_gear_contains(base_url, 1, "\"pending\":[2,3]", 6000) != 0) return 2;

    if (http_post_json(base_url, "/api/shift",
                       "{\"interval_ms\":800}", &status) != 0 || status >= 300) return 2;
    if (drive_wait_gear_contains(base_url, 2, "\"pending\":[1]", 6000) != 0) return 2;

    if (http_post_json(base_url, "/api/resume", "{}", &status) != 0 || status >= 300) return 2;
    timer_sleep_ms(200);

    Buffer report = {0};
    if (http_request(base_url, "/api/report?compact=1", "GET", NULL, &status, &report) != 0 || status != 200) {
        fprintf(stderr, "[drive] report fetch failed (status=%d)\n", status);
        free(report.data);
        return 2;
    }
    printf("\n[drive] compact report:\n%s\n\n", report.data);

    char *g1 = extract_gear_object(report.data, 1);
    char *g2 = extract_gear_object(report.data, 2);
    int ok = 1;
    if (!g1 || !g2) {
        printf("DRIVE ASSERT FAIL: could not locate both gear objects\n");
        ok = 0;
    } else {
        struct { const char *label; int cond; } checks[] = {
            {"gear1 sampled == [1]", json_has(g1, "\"sampled\":[1]")},
            {"gear1 missed  == [2,3]", json_has(g1, "\"missed\":[2,3]")},
            {"gear1 pending == []", json_has(g1, "\"pending\":[]")},
            {"gear2 sampled == [1]", json_has(g2, "\"sampled\":[1]")},
            {"gear2 missed  == []", json_has(g2, "\"missed\":[]")},
            {"gear2 pending == []", json_has(g2, "\"pending\":[]")},
        };
        for (size_t i = 0; i < sizeof(checks) / sizeof(checks[0]); i++) {
            printf("DRIVE ASSERT %s: %s\n", checks[i].cond ? "PASS" : "FAIL", checks[i].label);
            if (!checks[i].cond) ok = 0;
        }
    }
    free(g1); free(g2); free(report.data);
    printf("DRIVE RESULT: %s\n", ok ? "PASS" : "FAIL");
    return ok ? 0 : 1;
}

/* ----------------------------------------------------------------------- */

static void usage(const char *prog) {
    printf("Usage:\n");
    printf("  %s                run standalone timerfd canonical scenario demo\n", prog);
    printf("  %s --demo         same as default\n", prog);
    printf("  %s --drive URL    drive the diagnostic API over HTTP, e.g.\n", prog);
    printf("                    %s --drive http://127.0.0.1:8080\n", prog);
    printf("  %s --help         this help\n", prog);
}

int main(int argc, char **argv) {
    if (argc >= 2 && (strcmp(argv[1], "-h") == 0 || strcmp(argv[1], "--help") == 0)) {
        usage(argv[0]);
        return 0;
    }
    if (argc >= 2 && strcmp(argv[1], "--drive") == 0) {
        const char *url = (argc >= 3 && strncmp(argv[2], "http", 4) == 0)
                              ? argv[2] : "http://127.0.0.1:8080";
        return run_drive(url);
    }
    if (argc >= 2 && strcmp(argv[1], "--demo") != 0) {
        usage(argv[0]);
        return 2;
    }
    return run_demo();
}
