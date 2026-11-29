// Native libllama C++17 full-vocab PMI .gram distiller & exact phrase scorer.
//
// Directly calls libllama.so on GPU (zero HTTP/JSON overhead, zero raw-top-k truncation):
//   Stage 0: Exact 1-token (full vocab) and 2-token unigram baselines log P(w | PREFIX).
//   Stage 1: Full-vocab (~33k v1 tokens) clp + 0.65*PMI top-120 + TRUE EOS (no comma) + top-k v2 triggers.
//   Stage 2: Full-vocab 2-token 1-step expansion over all v2_by_t1[t1] targets.
//   score_phrases: Exact batched log P(phrase | PREFIX) for 100% pure Bayesian homophone trap audit.
//
// Build:
//   g++ -O3 -std=c++17 -fopenmp -I/path/to/llama-inc tools/gram/gram_distill.cc \
//       -L/path/to/llama-lib -Wl,-rpath,/path/to/llama-lib -lllama -lggml -lggml-base -o gram_distill

#include "llama.h"
#include "ggml-backend.h"

#include <algorithm>
#include <array>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <omp.h>
#include <sstream>
#include <string>
#include <unordered_map>
#include <utility>
#include <vector>

struct LexWord {
    std::string word;
    int clen = 0;
    int is_dom = 0;
    int64_t wt = 1;
    std::vector<llama_token> toks;
};

struct CtxItem {
    int mode = 0;
    std::string word;
    int clen = 0;
    int is_dom = 0;
    std::vector<llama_token> toks; // full prompt tokens: prefix[mode] + ctx_toks
};

struct V2Entry {
    llama_token t2;
    int word_idx; // index into v2_words
    int clen;
};

struct PendingS2 {
    int mode;
    int ctx_idx;
    int t1_idx; // index into v2_t1_list
    float clp1;
};

static std::vector<llama_token> tokenize_str(const llama_vocab* vocab, const std::string& s) {
    int32_t cap = (int32_t)s.size() + 16;
    std::vector<llama_token> out(cap);
    int32_t n = llama_tokenize(vocab, s.c_str(), (int32_t)s.size(), out.data(), cap, false, false);
    if (n < 0) {
        out.resize(-n);
        n = llama_tokenize(vocab, s.c_str(), (int32_t)s.size(), out.data(), -n, false, false);
    }
    out.resize(std::max(0, n));
    return out;
}

static float compute_lse(const float* logits, int n_vocab) {
    float mx = logits[0];
    for (int i = 1; i < n_vocab; ++i) {
        if (logits[i] > mx) mx = logits[i];
    }
    double sum = 0.0;
    for (int i = 0; i < n_vocab; ++i) {
        sum += std::exp((double)(logits[i] - mx));
    }
    return (float)(mx + std::log(sum));
}

static bool starts_with(const std::string& s, const std::string& pref) {
    return s.size() >= pref.size() && std::memcmp(s.data(), pref.data(), pref.size()) == 0;
}

static llama_context* create_ctx(llama_model* model, uint32_t n_ctx, uint32_t n_batch, uint32_t n_ubatch, uint32_t n_seq_max, uint32_t n_outputs_max) {
    llama_context_params cp = llama_context_default_params();
    cp.n_ctx = n_ctx;
    cp.n_batch = n_batch;
    cp.n_ubatch = n_ubatch;
    cp.n_seq_max = n_seq_max;
    cp.n_rs_seq = 0;
    cp.n_outputs_max = n_outputs_max;
    cp.n_threads = 8;
    cp.n_threads_batch = 8;
    cp.flash_attn_type = LLAMA_FLASH_ATTN_TYPE_ENABLED;
    cp.kv_unified = true;
    cp.offload_kqv = true;
    cp.op_offload = true;
    cp.no_perf = true;
    return llama_init_from_model(model, cp);
}

static int g_dbg_calls = 0;

static void decode_last_batch(
    llama_context* ctx,
    llama_batch& batch,
    const std::vector<const std::vector<llama_token>*>& seqs,
    std::vector<int32_t>& last_idx
) {
    auto t0 = std::chrono::steady_clock::now();
    llama_memory_clear(llama_get_memory(ctx), true);
    auto t1 = std::chrono::steady_clock::now();
    int32_t idx = 0;
    last_idx.resize(seqs.size());
    for (size_t r = 0; r < seqs.size(); ++r) {
        const auto& toks = *seqs[r];
        for (size_t j = 0; j < toks.size(); ++j) {
            batch.token[idx] = toks[j];
            batch.pos[idx] = (llama_pos)j;
            batch.n_seq_id[idx] = 1;
            batch.seq_id[idx][0] = (llama_seq_id)r;
            batch.logits[idx] = (j + 1 == toks.size()) ? 1 : 0;
            if (j + 1 == toks.size()) last_idx[r] = idx;
            ++idx;
        }
    }
    batch.n_tokens = idx;
    int rc = llama_decode(ctx, batch);
    auto t2 = std::chrono::steady_clock::now();
    if (g_dbg_calls < 10) {
        double ms_clr = std::chrono::duration<double, std::milli>(t1 - t0).count();
        double ms_dec = std::chrono::duration<double, std::milli>(t2 - t1).count();
        std::fprintf(stderr, "  [dbg #%d] seqs=%zu toks=%d clear=%.1fms decode=%.1fms (%.1f seq/s)\n",
                     g_dbg_calls, seqs.size(), idx, ms_clr, ms_dec, seqs.size() * 1000.0 / std::max(ms_dec, 0.1));
        std::fflush(stderr);
        ++g_dbg_calls;
    }
    if (rc != 0) {
        std::fprintf(stderr, "FATAL: llama_decode returned %d (n_tokens=%d, n_seqs=%zu)\n", rc, idx, seqs.size());
        std::exit(2);
    }
}

static int cmd_distill(int argc, char** argv) {
    if (argc < 6) {
        std::fprintf(stderr, "Usage: %s distill <model.gguf> <lexicon.tsv> <contexts.tsv> <out_dir> [batch_size=128] [lib_dir]\n", argv[0]);
        return 1;
    }
    std::string model_path = argv[2];
    std::string lex_path = argv[3];
    std::string ctx_path = argv[4];
    std::string out_dir = argv[5];
    int max_bsz = (argc >= 7) ? std::atoi(argv[6]) : 128;
    std::string lib_dir = (argc >= 8) ? argv[7] : ".";

    auto t_start = std::chrono::steady_clock::now();
    ggml_backend_load_all_from_path(lib_dir.c_str());
    llama_backend_init();

    llama_model_params mp = llama_model_default_params();
    mp.n_gpu_layers = 999;
    std::fprintf(stderr, "[init] loading model %s ...\n", model_path.c_str());
    llama_model* model = llama_model_load_from_file(model_path.c_str(), mp);
    if (!model) {
        std::fprintf(stderr, "FATAL: failed to load model\n");
        return 1;
    }
    const llama_vocab* vocab = llama_model_get_vocab(model);
    int n_vocab = llama_vocab_n_tokens(vocab);
    std::fprintf(stderr, "[init] model loaded, n_vocab=%d\n", n_vocab);

    const uint32_t N_UBATCH = 2048;
    const uint32_t N_BATCH = 4096;
    const uint32_t N_CTX = 4096;
    llama_context* ctx = create_ctx(model, N_CTX, N_BATCH, N_UBATCH, (uint32_t)max_bsz, (uint32_t)(max_bsz + 16));
    if (!ctx) {
        std::fprintf(stderr, "FATAL: failed to create llama_context\n");
        return 1;
    }
    llama_batch batch = llama_batch_init(N_BATCH, 0, 1);

    const std::array<std::string, 5> prefixes = {
        "常见中文语句片段：",
        "计算机科学与人工智能技术讨论：",
        "，",
        "话说回来，",
        "调查结果表明，",
    };
    std::array<std::vector<llama_token>, prefixes.size()> prefix_toks;
    for (size_t mode = 0; mode < prefixes.size(); ++mode) {
        prefix_toks[mode] = tokenize_str(vocab, prefixes[mode]);
        std::fprintf(stderr, "[prefix] mode=%zu len=%zu str=%s\n", mode, prefix_toks[mode].size(), prefixes[mode].c_str());
    }

    // TRUE EOS tokens ONLY (NO comma "，"!)
    std::vector<llama_token> eos_toks;
    for (const char* s : {"。", "！", "？", "；", "\n"}) {
        auto tv = tokenize_str(vocab, s);
        if (tv.size() == 1) eos_toks.push_back(tv[0]);
    }
    llama_token model_eos = llama_vocab_eos(vocab);
    if (model_eos >= 0) eos_toks.push_back(model_eos);
    std::sort(eos_toks.begin(), eos_toks.end());
    eos_toks.erase(std::unique(eos_toks.begin(), eos_toks.end()), eos_toks.end());
    std::fprintf(stderr, "[eos] %zu true EOS token ids (no comma)\n", eos_toks.size());

    // Load lexicon.tsv
    std::vector<LexWord> v1_words;
    std::vector<LexWord> v2_words;
    std::unordered_map<llama_token, int> t1_to_idx;
    std::vector<llama_token> v2_t1_list;
    std::vector<std::vector<V2Entry>> v2_by_t1;
    std::vector<int> v2_t1_min_clen;
    std::vector<int> v2_t1_max_clen;

    {
        std::ifstream fin(lex_path);
        if (!fin) { std::fprintf(stderr, "FATAL: cannot open %s\n", lex_path.c_str()); return 1; }
        std::string line;
        while (std::getline(fin, line)) {
            if (line.empty()) continue;
            std::istringstream iss(line);
            LexWord lw;
            if (!(iss >> lw.word >> lw.clen >> lw.is_dom >> lw.wt)) continue;
            lw.toks = tokenize_str(vocab, lw.word);
            if (lw.toks.size() == 1) {
                v1_words.push_back(std::move(lw));
            } else if (lw.toks.size() == 2) {
                int w_idx = (int)v2_words.size();
                llama_token t1 = lw.toks[0];
                llama_token t2 = lw.toks[1];
                int clen = lw.clen;
                v2_words.push_back(std::move(lw));
                auto it = t1_to_idx.find(t1);
                int u;
                if (it == t1_to_idx.end()) {
                    u = (int)v2_t1_list.size();
                    t1_to_idx[t1] = u;
                    v2_t1_list.push_back(t1);
                    v2_by_t1.emplace_back();
                    v2_t1_min_clen.push_back(clen);
                    v2_t1_max_clen.push_back(clen);
                } else {
                    u = it->second;
                    v2_t1_min_clen[u] = std::min(v2_t1_min_clen[u], clen);
                    v2_t1_max_clen[u] = std::max(v2_t1_max_clen[u], clen);
                }
                v2_by_t1[u].push_back({t2, w_idx, clen});
            }
        }
    }
    std::fprintf(stderr, "[lexicon] v1=%zu, v2=%zu, unique_v2_t1=%zu\n", v1_words.size(), v2_words.size(), v2_t1_list.size());

    // Load contexts.tsv
    std::vector<CtxItem> contexts;
    std::array<bool, prefixes.size()> active_modes = {true, true, true};
    {
        std::ifstream fin(ctx_path);
        if (!fin) { std::fprintf(stderr, "FATAL: cannot open %s\n", ctx_path.c_str()); return 1; }
        std::string line;
        while (std::getline(fin, line)) {
            if (line.empty()) continue;
            std::istringstream iss(line);
            CtxItem ci;
            if (!(iss >> ci.mode >> ci.word >> ci.clen >> ci.is_dom)) continue;
            if (ci.mode < 0 || (size_t)ci.mode >= prefixes.size()) continue;
            auto wt = tokenize_str(vocab, ci.word);
            if (wt.empty()) continue;
            ci.toks.reserve(prefix_toks[ci.mode].size() + wt.size());
            ci.toks.insert(ci.toks.end(), prefix_toks[ci.mode].begin(), prefix_toks[ci.mode].end());
            ci.toks.insert(ci.toks.end(), wt.begin(), wt.end());
            active_modes[ci.mode] = true;
            contexts.push_back(std::move(ci));
        }
    }
    std::fprintf(stderr, "[contexts] loaded %zu contexts\n", contexts.size());

    // =========================================================================
    // STAGE 0: Exact 1-token (full vocab) and 2-token unigram baselines
    // =========================================================================
    std::array<std::vector<float>, prefixes.size()> root_lp;
    std::array<std::vector<float>, prefixes.size()> v1_blp;
    std::array<std::vector<float>, prefixes.size()> v2_blp;
    std::ofstream fout_uni(out_dir + "/unigrams.tsv");

    for (size_t m = 0; m < prefixes.size(); ++m) {
        if (!active_modes[m]) continue;
        auto t0 = std::chrono::steady_clock::now();
        std::vector<const std::vector<llama_token>*> one = {&prefix_toks[m]};
        std::vector<int32_t> last_idx;
        decode_last_batch(ctx, batch, one, last_idx);
        const float* logits = llama_get_logits_ith(ctx, last_idx[0]);
        float lse = compute_lse(logits, n_vocab);
        root_lp[m].resize(n_vocab);
        #pragma omp parallel for schedule(static)
        for (int i = 0; i < n_vocab; ++i) root_lp[m][i] = logits[i] - lse;

        v1_blp[m].resize(v1_words.size());
        for (size_t j = 0; j < v1_words.size(); ++j) {
            float lp = root_lp[m][v1_words[j].toks[0]];
            v1_blp[m][j] = lp;
            fout_uni << m << '\t' << v1_words[j].word << '\t' << std::fixed << std::setprecision(4) << lp << '\n';
        }

        // Exact 2-token unigram baseline: batch all unique v2_t1_list!
        v2_blp[m].assign(v2_words.size(), -25.0f);
        size_t p_len = prefix_toks[m].size();
        int bsz = std::min(max_bsz, (int)(N_UBATCH / (p_len + 1)));
        std::vector<std::vector<llama_token>> seq_buf(bsz);
        std::vector<const std::vector<llama_token>*> ptrs;
        ptrs.reserve(bsz);

        for (size_t s = 0; s < v2_t1_list.size(); s += (size_t)bsz) {
            size_t cnt = std::min((size_t)bsz, v2_t1_list.size() - s);
            ptrs.resize(cnt);
            for (size_t r = 0; r < cnt; ++r) {
                seq_buf[r] = prefix_toks[m];
                seq_buf[r].push_back(v2_t1_list[s + r]);
                ptrs[r] = &seq_buf[r];
            }
            decode_last_batch(ctx, batch, ptrs, last_idx);

            #pragma omp parallel for schedule(static)
            for (size_t r = 0; r < cnt; ++r) {
                const float* lg = llama_get_logits_ith(ctx, last_idx[r]);
                float r_lse = compute_lse(lg, n_vocab);
                size_t u = s + r;
                float lp1 = root_lp[m][v2_t1_list[u]];
                for (const auto& e : v2_by_t1[u]) {
                    v2_blp[m][e.word_idx] = lp1 + (lg[e.t2] - r_lse);
                }
            }
        }
        for (size_t j = 0; j < v2_words.size(); ++j) {
            fout_uni << m << '\t' << v2_words[j].word << '\t' << std::fixed << std::setprecision(4) << v2_blp[m][j] << '\n';
        }
        double dt = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
        std::fprintf(stderr, "[stage0] mode=%zu exact unigrams done (v1=%zu, v2=%zu) in %.1fs\n", m, v1_words.size(), v2_words.size(), dt);
    }
    fout_uni.close();

    // =========================================================================
    // STAGE 1: Full-vocab v1 (clp + 0.65*pmi top-120) + TRUE EOS + top-k v2_t1
    // =========================================================================
    std::ofstream fout_rear(out_dir + "/rear.tsv");
    std::ofstream fout_s1(out_dir + "/stage1.tsv");
    std::ofstream fout_b2(out_dir + "/bigram2.tsv");

    // Group context indices by (mode, token_len) for uniform batches
    std::vector<int> order(contexts.size());
    for (size_t i = 0; i < contexts.size(); ++i) order[i] = (int)i;
    std::sort(order.begin(), order.end(), [&](int a, int b) {
        if (contexts[a].mode != contexts[b].mode) return contexts[a].mode < contexts[b].mode;
        return contexts[a].toks.size() < contexts[b].toks.size();
    });

    std::vector<PendingS2> pending_s2;
    pending_s2.reserve(contexts.size() * 4);

    auto t_s1 = std::chrono::steady_clock::now();
    size_t s1_done = 0;
    size_t s1_hits_total = 0;

    struct Hit { float rk; int w_idx; float clp; float pmi; };
    struct T1Hit { float rk; int t1_idx; float clp1; };

    size_t pos = 0;
    while (pos < order.size()) {
        int cur_m = contexts[order[pos]].mode;
        size_t cur_len = contexts[order[pos]].toks.size();
        int bsz = std::min(max_bsz, std::max(1, (int)(N_UBATCH / std::max<size_t>(1, cur_len))));

        std::vector<int> batch_ids;
        std::vector<const std::vector<llama_token>*> ptrs;
        batch_ids.reserve(bsz);
        ptrs.reserve(bsz);
        while (pos < order.size() && (int)batch_ids.size() < bsz
               && contexts[order[pos]].mode == cur_m
               && contexts[order[pos]].toks.size() == cur_len) {
            int cid = order[pos++];
            batch_ids.push_back(cid);
            ptrs.push_back(&contexts[cid].toks);
        }

        std::vector<int32_t> last_idx;
        decode_last_batch(ctx, batch, ptrs, last_idx);

        size_t cnt = batch_ids.size();
        std::vector<float> batch_eos(cnt);
        std::vector<std::vector<Hit>> batch_hits(cnt);
        std::vector<std::vector<Hit>> batch_b2(cnt);
        std::vector<std::vector<T1Hit>> batch_t1(cnt);

        const int top_k_v1 = 120;
        const int top_k_b2 = 40;
        const int top_k_t1 = (cur_m == 1) ? 8 : 6;
        const bool scan_bigrams = cur_m == 0 || cur_m >= 3;
        const auto& cur_v1_blp = v1_blp[cur_m];
        const auto& cur_root_lp = root_lp[cur_m];

        #pragma omp parallel for schedule(static)
        for (size_t r = 0; r < cnt; ++r) {
            const CtxItem& ci = contexts[batch_ids[r]];
            const float* lg = llama_get_logits_ith(ctx, last_idx[r]);
            float lse = compute_lse(lg, n_vocab);

            // True EOS logsumexp (no comma)
            float emx = -1e9f;
            for (llama_token et : eos_toks) emx = std::max(emx, lg[et] - lse);
            double esum = 0.0;
            for (llama_token et : eos_toks) esum += std::exp((double)((lg[et] - lse) - emx));
            batch_eos[r] = (float)(emx + std::log(esum));

            // Full-vocab v1 scan (~33k tokens)
            auto& hits = batch_hits[r];
            auto& b2_hits = batch_b2[r];
            hits.reserve(256);
            if (scan_bigrams && ci.clen == 1) b2_hits.reserve(64);
            for (size_t j = 0; j < v1_words.size(); ++j) {
                int tot = ci.clen + v1_words[j].clen;
                if (tot == 2 && scan_bigrams) {
                    if (v1_words[j].word == ci.word) continue;
                    float clp = lg[v1_words[j].toks[0]] - lse;
                    if (clp < -6.0f) continue;
                    float pmi = clp - cur_v1_blp[j];
                    if (pmi < 2.2f) continue;
                    b2_hits.push_back({clp + 0.65f * pmi, (int)j, clp, pmi});
                    continue;
                }
                if (tot < 3 || tot > 5) continue;
                float clp = lg[v1_words[j].toks[0]] - lse;
                if (clp < -8.0f) continue;
                float pmi = clp - cur_v1_blp[j];
                if (pmi < 1.8f && !(clp >= -3.5f && pmi >= 1.0f)) continue;
                // Avoid self-repetition
                if (ci.clen >= 2 && (v1_words[j].word == ci.word || (v1_words[j].clen >= 2 && starts_with(ci.word, v1_words[j].word)))) {
                    continue;
                }
                hits.push_back({clp + 0.65f * pmi, (int)j, clp, pmi});
            }
            if ((int)hits.size() > top_k_v1) {
                std::partial_sort(hits.begin(), hits.begin() + top_k_v1, hits.end(),
                                  [](const Hit& a, const Hit& b) { return a.rk > b.rk; });
                hits.resize(top_k_v1);
            } else {
                std::sort(hits.begin(), hits.end(), [](const Hit& a, const Hit& b) { return a.rk > b.rk; });
            }
            if ((int)b2_hits.size() > top_k_b2) {
                std::partial_sort(b2_hits.begin(), b2_hits.begin() + top_k_b2, b2_hits.end(),
                                  [](const Hit& a, const Hit& b) { return a.rk > b.rk; });
                b2_hits.resize(top_k_b2);
            } else {
                std::sort(b2_hits.begin(), b2_hits.end(), [](const Hit& a, const Hit& b) { return a.rk > b.rk; });
            }

            // Full-vocab v2_t1 scan (for 2-token expansion when ctx_clen <= 3)
            if (ci.clen <= 3) {
                auto& t1s = batch_t1[r];
                t1s.reserve(64);
                for (size_t u = 0; u < v2_t1_list.size(); ++u) {
                    if (ci.clen + v2_t1_min_clen[u] > 5 || ci.clen + v2_t1_max_clen[u] < 3) continue;
                    llama_token t1 = v2_t1_list[u];
                    float clp1 = lg[t1] - lse;
                    if (clp1 < -6.5f) continue;
                    float pmi1 = clp1 - cur_root_lp[t1];
                    if (pmi1 < 1.3f) continue;
                    t1s.push_back({clp1 + 0.60f * pmi1, (int)u, clp1});
                }
                if ((int)t1s.size() > top_k_t1) {
                    std::partial_sort(t1s.begin(), t1s.begin() + top_k_t1, t1s.end(),
                                      [](const T1Hit& a, const T1Hit& b) { return a.rk > b.rk; });
                    t1s.resize(top_k_t1);
                } else {
                    std::sort(t1s.begin(), t1s.end(), [](const T1Hit& a, const T1Hit& b) { return a.rk > b.rk; });
                }
            }
        }

        // Write batch outputs
        for (size_t r = 0; r < cnt; ++r) {
            const CtxItem& ci = contexts[batch_ids[r]];
            if (ci.clen >= 2 && ci.clen <= 4 && batch_eos[r] >= -3.5f) {
                fout_rear << ci.mode << '\t' << ci.word << '\t' << std::fixed << std::setprecision(4) << batch_eos[r] << '\n';
            }
            for (const auto& h : batch_hits[r]) {
                fout_s1 << ci.mode << '\t' << ci.word << '\t' << v1_words[h.w_idx].word
                        << '\t' << std::fixed << std::setprecision(4) << h.clp << '\t' << h.pmi << '\n';
            }
            for (const auto& h : batch_b2[r]) {
                fout_b2 << ci.mode << '\t' << ci.word << '\t' << v1_words[h.w_idx].word
                        << '\t' << std::fixed << std::setprecision(4) << h.clp << '\t' << h.pmi << '\n';
            }
            s1_hits_total += batch_hits[r].size();
            for (const auto& t1h : batch_t1[r]) {
                pending_s2.push_back({ci.mode, batch_ids[r], t1h.t1_idx, t1h.clp1});
            }
        }

        s1_done += cnt;
        if (s1_done % 4096 < cnt || s1_done == contexts.size()) {
            double dt = std::max(0.1, std::chrono::duration<double>(std::chrono::steady_clock::now() - t_s1).count());
            double rate = s1_done / dt;
            double eta = (contexts.size() - s1_done) / std::max(rate, 0.1);
            std::fprintf(stderr, "  [stage1] %zu/%zu (%.1f ctx/s, ETA %.1fm, hits=%zu, s2_q=%zu)\n",
                         s1_done, contexts.size(), rate, eta / 60.0, s1_hits_total, pending_s2.size());
        }
    }
    fout_rear.close();
    fout_s1.close();
    fout_b2.close();

    // =========================================================================
    // STAGE 2: Full-vocab 2-token 1-step expansion
    // =========================================================================
    std::ofstream fout_s2(out_dir + "/stage2.tsv");
    std::sort(pending_s2.begin(), pending_s2.end(), [&](const PendingS2& a, const PendingS2& b) {
        if (a.mode != b.mode) return a.mode < b.mode;
        return contexts[a.ctx_idx].toks.size() < contexts[b.ctx_idx].toks.size();
    });
    std::fprintf(stderr, "[stage2] total expansions = %zu\n", pending_s2.size());

    auto t_s2 = std::chrono::steady_clock::now();
    size_t s2_done = 0;
    size_t s2_hits_total = 0;

    struct S2Hit { int w_idx; float clp; float pmi; };

    pos = 0;
    while (pos < pending_s2.size()) {
        int cur_m = pending_s2[pos].mode;
        size_t cur_len = contexts[pending_s2[pos].ctx_idx].toks.size() + 1;
        int bsz = std::min(max_bsz, std::max(1, (int)(N_UBATCH / std::max<size_t>(1, cur_len))));

        size_t start_pos = pos;
        while (pos < pending_s2.size() && (int)(pos - start_pos) < bsz
               && pending_s2[pos].mode == cur_m
               && contexts[pending_s2[pos].ctx_idx].toks.size() + 1 == cur_len) {
            ++pos;
        }
        size_t cnt = pos - start_pos;
        std::vector<std::vector<llama_token>> seq_buf(cnt);
        std::vector<const std::vector<llama_token>*> ptrs(cnt);
        for (size_t r = 0; r < cnt; ++r) {
            const auto& ps = pending_s2[start_pos + r];
            seq_buf[r] = contexts[ps.ctx_idx].toks;
            seq_buf[r].push_back(v2_t1_list[ps.t1_idx]);
            ptrs[r] = &seq_buf[r];
        }

        std::vector<int32_t> last_idx;
        decode_last_batch(ctx, batch, ptrs, last_idx);

        std::vector<std::vector<S2Hit>> batch_s2(cnt);
        const auto& cur_v2_blp = v2_blp[cur_m];

        #pragma omp parallel for schedule(static)
        for (size_t r = 0; r < cnt; ++r) {
            const auto& ps = pending_s2[start_pos + r];
            const CtxItem& ci = contexts[ps.ctx_idx];
            const float* lg = llama_get_logits_ith(ctx, last_idx[r]);
            float lse = compute_lse(lg, n_vocab);
            auto& hits = batch_s2[r];
            for (const auto& e : v2_by_t1[ps.t1_idx]) {
                int tot = ci.clen + e.clen;
                if (tot < 3 || tot > 5) continue;
                float clp = ps.clp1 + (lg[e.t2] - lse);
                if (clp < -8.5f) continue;
                float pmi = clp - cur_v2_blp[e.word_idx];
                if (pmi < 2.0f) continue;
                if (ci.clen >= 2 && v2_words[e.word_idx].word == ci.word) continue;
                hits.push_back({e.word_idx, clp, pmi});
            }
        }

        for (size_t r = 0; r < cnt; ++r) {
            const auto& ps = pending_s2[start_pos + r];
            const CtxItem& ci = contexts[ps.ctx_idx];
            for (const auto& h : batch_s2[r]) {
                fout_s2 << ci.mode << '\t' << ci.word << '\t' << v2_words[h.w_idx].word
                        << '\t' << std::fixed << std::setprecision(4) << h.clp << '\t' << h.pmi << '\n';
            }
            s2_hits_total += batch_s2[r].size();
        }

        s2_done += cnt;
        if (s2_done % 8192 < cnt || s2_done == pending_s2.size()) {
            double dt = std::max(0.1, std::chrono::duration<double>(std::chrono::steady_clock::now() - t_s2).count());
            double rate = s2_done / dt;
            double eta = (pending_s2.size() - s2_done) / std::max(rate, 0.1);
            std::fprintf(stderr, "  [stage2] %zu/%zu (%.1f ext/s, ETA %.1fm, hits=%zu)\n",
                         s2_done, pending_s2.size(), rate, eta / 60.0, s2_hits_total);
        }
    }
    fout_s2.close();

    double total_dt = std::chrono::duration<double>(std::chrono::steady_clock::now() - t_start).count();
    std::fprintf(stderr, "[distill] ALL DONE in %.1f min! s1_hits=%zu, s2_hits=%zu\n",
                 total_dt / 60.0, s1_hits_total, s2_hits_total);

    llama_batch_free(batch);
    llama_free(ctx);
    llama_model_free(model);
    llama_backend_free();
    return 0;
}

static int cmd_score_phrases(int argc, char** argv) {
    if (argc < 5) {
        std::fprintf(stderr, "Usage: %s score_phrases <model.gguf> <phrases.txt> <out.tsv> [prefix=，] [batch_size=128] [lib_dir]\n", argv[0]);
        return 1;
    }
    std::string model_path = argv[2];
    std::string in_path = argv[3];
    std::string out_path = argv[4];
    std::string prefix = (argc >= 6) ? argv[5] : "，";
    int max_bsz = (argc >= 7) ? std::atoi(argv[6]) : 128;
    std::string lib_dir = (argc >= 8) ? argv[7] : ".";

    ggml_backend_load_all_from_path(lib_dir.c_str());
    llama_backend_init();

    llama_model_params mp = llama_model_default_params();
    mp.n_gpu_layers = 999;
    llama_model* model = llama_model_load_from_file(model_path.c_str(), mp);
    if (!model) { std::fprintf(stderr, "FATAL: model load failed\n"); return 1; }
    const llama_vocab* vocab = llama_model_get_vocab(model);
    int n_vocab = llama_vocab_n_tokens(vocab);

    const uint32_t N_UBATCH = 2048;
    const uint32_t N_BATCH = 4096;
    const uint32_t N_CTX = 4096;
    llama_context* ctx = create_ctx(model, N_CTX, N_BATCH, N_UBATCH, (uint32_t)max_bsz, 640);
    if (!ctx) { std::fprintf(stderr, "FATAL: ctx init failed\n"); return 1; }
    llama_batch batch = llama_batch_init(N_BATCH, 0, 1);

    auto p_toks = tokenize_str(vocab, prefix);
    size_t plen = p_toks.size();

    struct Item { std::string text; std::vector<llama_token> wtoks; };
    std::vector<Item> items;
    {
        std::ifstream fin(in_path);
        std::string line;
        while (std::getline(fin, line)) {
            if (line.empty()) continue;
            auto wt = tokenize_str(vocab, line);
            if (!wt.empty()) items.push_back({line, std::move(wt)});
        }
    }
    std::fprintf(stderr, "[score_phrases] loaded %zu phrases (prefix_len=%zu)\n", items.size(), plen);

    std::vector<int> order(items.size());
    for (size_t i = 0; i < items.size(); ++i) order[i] = (int)i;
    std::sort(order.begin(), order.end(), [&](int a, int b) { return items[a].wtoks.size() < items[b].wtoks.size(); });

    std::ofstream fout(out_path);
    auto t0 = std::chrono::steady_clock::now();
    size_t done = 0;
    size_t pos = 0;

    while (pos < order.size()) {
        size_t wlen = items[order[pos]].wtoks.size();
        size_t seq_len = plen + wlen - 1; // feed p[0..plen-1] + w[0..wlen-2], predict w[0..wlen-1] at positions plen-1 .. plen+wlen-2
        int bsz = std::min(max_bsz, std::min((int)(N_UBATCH / std::max<size_t>(1, seq_len)), (int)(512 / std::max<size_t>(1, wlen))));
        bsz = std::max(1, bsz);

        std::vector<int> batch_ids;
        batch_ids.reserve(bsz);
        while (pos < order.size() && (int)batch_ids.size() < bsz && items[order[pos]].wtoks.size() == wlen) {
            batch_ids.push_back(order[pos++]);
        }

        llama_memory_clear(llama_get_memory(ctx), true);
        int32_t idx = 0;
        std::vector<int32_t> first_out_idx(batch_ids.size());
        for (size_t r = 0; r < batch_ids.size(); ++r) {
            const auto& wt = items[batch_ids[r]].wtoks;
            for (size_t j = 0; j < plen; ++j) {
                batch.token[idx] = p_toks[j];
                batch.pos[idx] = (llama_pos)j;
                batch.n_seq_id[idx] = 1;
                batch.seq_id[idx][0] = (llama_seq_id)r;
                bool want = (j + 1 == plen);
                batch.logits[idx] = want ? 1 : 0;
                if (want) first_out_idx[r] = idx;
                ++idx;
            }
            for (size_t j = 0; j + 1 < wlen; ++j) {
                batch.token[idx] = wt[j];
                batch.pos[idx] = (llama_pos)(plen + j);
                batch.n_seq_id[idx] = 1;
                batch.seq_id[idx][0] = (llama_seq_id)r;
                batch.logits[idx] = 1;
                ++idx;
            }
        }
        batch.n_tokens = idx;
        int rc = llama_decode(ctx, batch);
        if (rc != 0) {
            std::fprintf(stderr, "FATAL: score_phrases llama_decode=%d\n", rc);
            return 2;
        }

        std::vector<float> scores(batch_ids.size());
        #pragma omp parallel for schedule(static)
        for (size_t r = 0; r < batch_ids.size(); ++r) {
            const auto& wt = items[batch_ids[r]].wtoks;
            double tot = 0.0;
            for (size_t j = 0; j < wlen; ++j) {
                const float* lg = llama_get_logits_ith(ctx, first_out_idx[r] + (int32_t)j);
                float lse = compute_lse(lg, n_vocab);
                tot += (double)(lg[wt[j]] - lse);
            }
            scores[r] = (float)tot;
        }

        for (size_t r = 0; r < batch_ids.size(); ++r) {
            fout << items[batch_ids[r]].text << '\t' << std::fixed << std::setprecision(4) << scores[r] << '\n';
        }
        done += batch_ids.size();
        if (done % 4096 < batch_ids.size() || done == items.size()) {
            double dt = std::max(0.1, std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count());
            std::fprintf(stderr, "  [score_phrases] %zu/%zu (%.1f p/s)\n", done, items.size(), done / dt);
        }
    }
    fout.close();

    llama_batch_free(batch);
    llama_free(ctx);
    llama_model_free(model);
    llama_backend_free();
    return 0;
}

int main(int argc, char** argv) {
    if (argc < 2) {
        std::fprintf(stderr, "Usage: %s <distill|score_phrases> ...\n", argv[0]);
        return 1;
    }
    std::string cmd = argv[1];
    if (cmd == "distill") return cmd_distill(argc, argv);
    if (cmd == "score_phrases") return cmd_score_phrases(argc, argv);
    std::fprintf(stderr, "Unknown command: %s\n", cmd.c_str());
    return 1;
}
