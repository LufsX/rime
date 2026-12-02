// Multi-mode librime benchmark probe for LufsX/rime.
//
// Reads tab-separated commands on stdin and writes tab-separated results on stdout:
//   TOP  <k>  <code>                         -> TOP\t<us>\t<c1|c2|...|cK>
//   CTX  <k>  <ctx_code>  <ctx_text>  <code> -> CTX\t<us>\t<ctx_ok>\t<c1|c2|...|cK>
//   OPT  <option_name>  <0|1>                -> OPT\t<option_name>\t<0|1>
//   PRED <k>  <ctx_code>  <ctx_text>         -> PRED\t<ctx_ok>\t<c1|c2|...|cK>
//   KEYS <keys>                              -> KEYS\t<commit_text>
//   KEY  <keycode_hex> <mask_hex>             -> KEY\t<handled>\t<commit_text>
//   CLEAR                                     -> CLEAR (frontend clears composition)
//   CONTROLS                                 -> CONTROLS\t<pass_count>/6\t<detail>
//
// Compile on macOS with Squirrel installed:
//   cc -O2 -I tools/bench tools/bench/rime_probe.c \
//      "/Library/Input Methods/Squirrel.app/Contents/Frameworks/librime.1.dylib" \
//      -Wl,-rpath,"/Library/Input Methods/Squirrel.app/Contents/Frameworks" \
//      -o tools/.cache/bench/rime_probe

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/time.h>
#include "rime_api.h"

static long long now_us(void) {
    struct timeval tv;
    gettimeofday(&tv, NULL);
    return (long long)tv.tv_sec * 1000000LL + (long long)tv.tv_usec;
}

static void type_keys(RimeApi *api, RimeSessionId session, const char *code) {
    for (const char *p = code; *p; ++p) {
        api->process_key(session, (int)(unsigned char)(*p), 0);
    }
}

static void print_top_k(RimeApi *api, RimeSessionId session, int k) {
    RimeCandidateListIterator it;
    int cnt = 0;
    if (api->candidate_list_begin(session, &it)) {
        while (cnt < k && api->candidate_list_next(&it)) {
            if (cnt > 0) putchar('|');
            if (it.candidate.text) {
                for (const char *p = it.candidate.text; *p; ++p) {
                    if (*p == '\t' || *p == '\n' || *p == '|') putchar(' ');
                    else putchar(*p);
                }
            }
            ++cnt;
        }
        api->candidate_list_end(&it);
    }
}

static int commit_matching(RimeApi *api, RimeSessionId session, const char *code, const char *target) {
    api->clear_composition(session);
    type_keys(api, session, code);
    // Find target within top 20 candidates and select it cleanly; fallback to space (cand 0) if top1 matches
    RimeCandidateListIterator it;
    int idx = -1;
    int cur = 0;
    if (api->candidate_list_begin(session, &it)) {
        while (cur < 20 && api->candidate_list_next(&it)) {
            if (it.candidate.text && strcmp(it.candidate.text, target) == 0) {
                idx = cur;
                break;
            }
            ++cur;
        }
        api->candidate_list_end(&it);
    }
    if (idx < 0) return 0;
    if (!api->select_candidate(session, idx)) return 0;
    RIME_STRUCT(RimeCommit, commit);
    int ok = 0;
    if (api->get_commit(session, &commit)) {
        ok = (commit.text && strcmp(commit.text, target) == 0);
        api->free_commit(&commit);
    }
    return ok;
}

static int first_is(RimeApi *api, RimeSessionId session, const char *expected) {
    RimeCandidateListIterator it;
    if (!api->candidate_list_begin(session, &it)) return !expected;
    int has = api->candidate_list_next(&it);
    int matches = expected ? (has && it.candidate.text && strcmp(it.candidate.text, expected) == 0) : !has;
    api->candidate_list_end(&it);
    return matches;
}

static int commit_is(RimeApi *api, RimeSessionId session, const char *expected) {
    RIME_STRUCT(RimeCommit, commit);
    if (!api->get_commit(session, &commit)) return 0;
    int matches = commit.text && strcmp(commit.text, expected) == 0;
    api->free_commit(&commit);
    return matches;
}

static void run_controls(RimeApi *api, RimeSessionId session) {
    const char *tests[] = {"disabled", "esc", "backspace", "typing", "number_selection", "option_toggle"};
    int pass = 0;
    char detail[512] = "";
    for (int i = 0; i < 6; ++i) {
        api->clear_composition(session);
        api->set_option(session, "prediction", i > 0 ? True : False);
        type_keys(api, session, "xi'an ");
        int good = commit_is(api, session, "西安") && first_is(api, session, i ? "旅游" : NULL);
        switch (i) {
            case 1: api->process_key(session, 0xff1b, 0); good &= first_is(api, session, NULL); break;
            case 2: api->process_key(session, 0xff08, 0); good &= first_is(api, session, NULL); break;
            case 3: type_keys(api, session, "ni'hao "); good &= commit_is(api, session, "你好"); break;
            case 4: type_keys(api, session, "1"); good &= commit_is(api, session, "旅游") && first_is(api, session, NULL); break;
            case 5: api->set_option(session, "prediction", False); good &= first_is(api, session, NULL); break;
        }
        pass += good;
        if (i > 0) strcat(detail, ",");
        strcat(detail, tests[i]);
        strcat(detail, good ? "=PASS" : "=FAIL");
    }
    api->set_option(session, "prediction", False);
    printf("CONTROLS\t%d/6\t%s\n", pass, detail);
}

int main(int argc, char **argv) {
    if (argc != 4) {
        fprintf(stderr, "Usage: %s <user_data_dir> <shared_data_dir> <schema_id>\n", argv[0]);
        return 2;
    }
    RimeApi *api = rime_get_api();
    RIME_STRUCT(RimeTraits, traits);
    traits.user_data_dir = argv[1];
    traits.shared_data_dir = argv[2];
    traits.app_name = "rime.bench-probe";
    traits.min_log_level = 3;
    api->setup(&traits);
    api->initialize(&traits);

    RimeSessionId session = api->create_session();
    if (!api->select_schema(session, argv[3])) {
        fprintf(stderr, "Failed to select schema: %s\n", argv[3]);
        return 2;
    }
    // Default prediction off unless explicitly enabled via OPT/PRED/CONTROLS
    api->set_option(session, "prediction", False);

    char line[2048];
    while (fgets(line, sizeof(line), stdin)) {
        size_t len = strlen(line);
        while (len > 0 && (line[len - 1] == '\n' || line[len - 1] == '\r')) line[--len] = '\0';
        if (len == 0) continue;

        char *f[6] = {NULL};
        int nf = 0;
        char *p = line;
        while (nf < 6) {
            f[nf++] = p;
            char *tab = strchr(p, '\t');
            if (!tab) break;
            *tab = '\0';
            p = tab + 1;
        }

        if (strcmp(f[0], "TOP") == 0 && nf >= 3) {
            int k = atoi(f[1]);
            api->clear_composition(session);
            long long t0 = now_us();
            type_keys(api, session, f[2]);
            long long dt = now_us() - t0;
            printf("TOP\t%lld\t", dt);
            print_top_k(api, session, k);
            putchar('\n');
        } else if (strcmp(f[0], "CTX") == 0 && nf >= 5) {
            int k = atoi(f[1]);
            int ok = commit_matching(api, session, f[2], f[3]);
            long long t0 = now_us();
            type_keys(api, session, f[4]);
            long long dt = now_us() - t0;
            printf("CTX\t%lld\t%d\t", dt, ok);
            print_top_k(api, session, k);
            putchar('\n');
        } else if (strcmp(f[0], "OPT") == 0 && nf >= 3) {
            int val = atoi(f[2]);
            api->set_option(session, f[1], val ? True : False);
            printf("OPT\t%s\t%d\n", f[1], val ? 1 : 0);
        } else if (strcmp(f[0], "PRED") == 0 && nf >= 4) {
            int k = atoi(f[1]);
            api->set_option(session, "prediction", True);
            int ok = commit_matching(api, session, f[2], f[3]);
            printf("PRED\t%d\t", ok);
            print_top_k(api, session, k);
            putchar('\n');
            api->set_option(session, "prediction", False);
        } else if (strcmp(f[0], "CLEAR") == 0) {
            api->clear_composition(session);
            puts("CLEAR");
        } else if (strcmp(f[0], "KEY") == 0 && nf >= 3) {
            int code = (int)strtoul(f[1], NULL, 16);
            int mask = (int)strtoul(f[2], NULL, 16);
            int handled = api->process_key(session, code, mask);
            RIME_STRUCT(RimeCommit, commit);
            int committed = api->get_commit(session, &commit);
            printf("KEY\t%d\t%s\n", handled, committed ? commit.text : "");
            if (committed) api->free_commit(&commit);
        } else if (strcmp(f[0], "KEYS") == 0 && nf >= 2) {
            api->clear_composition(session);
            char out[8192];
            size_t olen = 0;
            out[0] = '\0';
            for (const char *q = f[1]; *q; ++q) {
                unsigned char ch = (unsigned char)*q;
                int keycode = (int)ch;
                int mask = 0;
                if (ch >= 'A' && ch <= 'Z') {
                    keycode = (int)ch;
                }
                api->process_key(session, keycode, mask);
                RimeCommit commit;
                memset(&commit, 0, sizeof(commit));
                if (api->get_commit(session, &commit)) {
                    if (commit.text) {
                        size_t l = strlen(commit.text);
                        if (olen + l < sizeof(out) - 1) {
                            memcpy(out + olen, commit.text, l);
                            olen += l;
                            out[olen] = '\0';
                        }
                    }
                    api->free_commit(&commit);
                }
            }
            printf("KEYS\t%s\n", out);
        } else if (strcmp(f[0], "CONTROLS") == 0) {
            run_controls(api, session);
        }
        fflush(stdout);
    }

    api->destroy_session(session);
    api->finalize();
    return 0;
}
