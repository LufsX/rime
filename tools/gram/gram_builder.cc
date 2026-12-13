// Standalone Rime::Grammar/1.0 (.gram) compiler, dumper & query tool.
// Build: c++ -O3 -std=c++17 tools/gram/gram_builder.cc -o tools/gram/gram_builder
// Uses BSD-licensed Darts-clone v0.32 (darts.h) and lotem/librime-octagram key encoding.
#include <algorithm>
#include <cerrno>
#include <climits>
#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iostream>
#include <string>
#include <utility>
#include <vector>

#include "darts.h"

struct GramHeader {
  char format[32];
  uint32_t db_checksum;
  uint32_t double_array_size;
  int32_t array_offset_rel;
};

static inline void strip_eol(std::string& s) {
  while (!s.empty() && (s.back() == '\r' || s.back() == '\n')) s.pop_back();
}

static inline bool parse_int(const std::string& s, int& out) {
  if (s.empty()) return false;
  char* end = nullptr;
  errno = 0;
  long v = std::strtol(s.c_str(), &end, 10);
  if (errno != 0 || end == s.c_str()) return false;
  while (*end == ' ' || *end == '\t') ++end;
  if (*end != '\0' || v < INT_MIN || v > INT_MAX) return false;
  out = static_cast<int>(v);
  return true;
}

static inline bool next_utf8(const unsigned char*& p, const unsigned char* end, uint32_t& u) {
  if (p >= end) return false;
  unsigned char b0 = *p;
  if (b0 < 0x80) { u = b0; ++p; return true; }
  if ((b0 & 0xE0) == 0xC0 && p + 1 < end && (p[1] & 0xC0) == 0x80) {
    u = ((uint32_t(b0 & 0x1F)) << 6) | uint32_t(p[1] & 0x3F);
    p += 2;
    return u >= 0x80;
  }
  if ((b0 & 0xF0) == 0xE0 && p + 2 < end && (p[1] & 0xC0) == 0x80 && (p[2] & 0xC0) == 0x80) {
    u = ((uint32_t(b0 & 0x0F)) << 12) | ((uint32_t(p[1] & 0x3F)) << 6) | uint32_t(p[2] & 0x3F);
    p += 3;
    return u >= 0x800 && !(u >= 0xD800 && u <= 0xDFFF);
  }
  if ((b0 & 0xF8) == 0xF0 && p + 3 < end && (p[1] & 0xC0) == 0x80 && (p[2] & 0xC0) == 0x80 && (p[3] & 0xC0) == 0x80) {
    u = ((uint32_t(b0 & 0x07)) << 18) | ((uint32_t(p[1] & 0x3F)) << 12) |
        ((uint32_t(p[2] & 0x3F)) << 6) | uint32_t(p[3] & 0x3F);
    p += 4;
    return u >= 0x10000 && u <= 0x10FFFF;
  }
  ++p;
  return false;
}

static std::string encode_key(const std::string& utf8) {
  std::string out;
  out.reserve(utf8.size());
  const auto* p = reinterpret_cast<const unsigned char*>(utf8.data());
  const auto* end = p + utf8.size();
  while (p < end) {
    uint32_t u = 0;
    if (!next_utf8(p, end, u)) continue;
    if (u < 0x80) {
      out.push_back(u == 0 ? static_cast<char>(0xE0) : static_cast<char>(u));
    } else if (u >= 0x4000 && u < 0xA000) {
      if ((u & 0xFF) == 0) {
        out.push_back(static_cast<char>(0xE1));
        out.push_back(static_cast<char>((u >> 8) + 0x40));
      } else {
        out.push_back(static_cast<char>((u >> 8) + 0x40));
        out.push_back(static_cast<char>(u & 0xFF));
      }
    } else {
      int bits = 32;
      uint32_t tmp = u;
      while (bits > 0 && (tmp & 0xFE000000u) == 0) { bits -= 7; tmp <<= 7; }
      int n = (bits + 6) / 7;
      out.push_back(static_cast<char>(0xE0 | n));
      while (n-- > 0) {
        out.push_back(static_cast<char>(((tmp >> 25) & 0x7F) | 0x80));
        tmp <<= 7;
      }
    }
  }
  return out;
}

static bool decode_key(const std::string& enc, std::string& utf8_out) {
  utf8_out.clear();
  size_t i = 0;
  while (i < enc.size()) {
    unsigned char b = static_cast<unsigned char>(enc[i]);
    uint32_t u = 0;
    if (b < 0x80) {
      u = b; ++i;
    } else if (b < 0xE0) {
      if (i + 1 >= enc.size()) return false;
      u = (uint32_t(b - 0x40) << 8) | uint32_t(static_cast<unsigned char>(enc[i + 1]));
      i += 2;
    } else if (b == 0xE0) {
      u = 0; ++i;
    } else if (b == 0xE1) {
      if (i + 1 >= enc.size()) return false;
      unsigned char b2 = static_cast<unsigned char>(enc[i + 1]);
      if (b2 < 0x40) return false;
      u = uint32_t(b2 - 0x40) << 8;
      i += 2;
    } else if (b >= 0xE2 && b <= 0xE5) {
      int n = b & 0x0F;
      if (i + static_cast<size_t>(n) >= enc.size()) return false;
      ++i;
      uint64_t acc = 0;
      for (int k = 0; k < n; ++k) {
        unsigned char bk = static_cast<unsigned char>(enc[i++]);
        if ((bk & 0x80) == 0) return false;
        acc = (acc << 7) | uint64_t(bk & 0x7F);
      }
      acc >>= 3;
      if (acc > 0x10FFFFULL) return false;
      u = static_cast<uint32_t>(acc);
    } else {
      return false;
    }
    if (u > 0x10FFFF || (u >= 0xD800 && u <= 0xDFFF)) return false;
    if (u < 0x80) {
      utf8_out.push_back(char(u));
    } else if (u < 0x800) {
      utf8_out.push_back(char(0xC0 | (u >> 6)));
      utf8_out.push_back(char(0x80 | (u & 0x3F)));
    } else if (u < 0x10000) {
      utf8_out.push_back(char(0xE0 | (u >> 12)));
      utf8_out.push_back(char(0x80 | ((u >> 6) & 0x3F)));
      utf8_out.push_back(char(0x80 | (u & 0x3F)));
    } else {
      utf8_out.push_back(char(0xF0 | (u >> 18)));
      utf8_out.push_back(char(0x80 | ((u >> 12) & 0x3F)));
      utf8_out.push_back(char(0x80 | ((u >> 6) & 0x3F)));
      utf8_out.push_back(char(0x80 | (u & 0x3F)));
    }
  }
  return true;
}

static bool load_gram(const std::string& path, std::vector<char>& buf, Darts::DoubleArray& da) {
  std::ifstream fin(path, std::ios::binary | std::ios::ate);
  if (!fin) return false;
  size_t file_size = static_cast<size_t>(fin.tellg());
  if (file_size < sizeof(GramHeader)) return false;
  GramHeader hdr{};
  fin.seekg(0);
  if (!fin.read(reinterpret_cast<char*>(&hdr), sizeof(hdr))) return false;
  if (std::strncmp(hdr.format, "Rime::Grammar/", 14) != 0) return false;
  int64_t start = static_cast<int64_t>(offsetof(GramHeader, array_offset_rel)) + hdr.array_offset_rel;
  size_t bytes = static_cast<size_t>(hdr.double_array_size) * 4ULL;
  if (start < static_cast<int64_t>(sizeof(GramHeader)) || static_cast<size_t>(start) + bytes > file_size) return false;
  buf.resize(bytes);
  fin.seekg(start);
  if (!fin.read(buf.data(), static_cast<std::streamsize>(bytes))) return false;
  da.set_array(buf.data(), hdr.double_array_size);
  return true;
}

int main(int argc, char** argv) {
  if (argc < 3) {
    std::cerr << "Usage:\n"
              << "  gram_builder build <entries.tsv> <out.gram>\n"
              << "  gram_builder dump  <in.gram> <out.tsv>\n"
              << "  gram_builder query <in.gram> <key1> [key2 ...]\n";
    return 1;
  }
  std::string cmd = argv[1];

  if (cmd == "build" && argc >= 4) {
    std::ifstream fin(argv[2]);
    if (!fin) { std::cerr << "Cannot open " << argv[2] << "\n"; return 1; }
    std::vector<std::pair<std::string, int>> kv;
    std::string line;
    while (std::getline(fin, line)) {
      strip_eol(line);
      if (line.empty() || line[0] == '#') continue;
      size_t tab = line.find('\t');
      if (tab == std::string::npos) continue;
      int v = 0;
      if (!parse_int(line.substr(tab + 1), v) || v <= 0) continue;
      std::string enc = encode_key(line.substr(0, tab));
      if (enc.empty() || enc.find('\0') != std::string::npos) continue;
      kv.emplace_back(std::move(enc), v);
    }
    if (fin.bad()) { std::cerr << "Failed to read " << argv[2] << "\n"; return 1; }
    if (kv.empty()) { std::cerr << "No valid entries\n"; return 1; }
    std::sort(kv.begin(), kv.end(), [](const auto& a, const auto& b) {
      int c = std::strcmp(a.first.c_str(), b.first.c_str());
      return c != 0 ? c < 0 : a.second > b.second;
    });
    size_t w = 0;
    for (size_t r = 0; r < kv.size(); ++r) {
      if (w == 0 || kv[r].first != kv[w - 1].first) {
        if (w != r) kv[w] = std::move(kv[r]);
        ++w;
      }
    }
    kv.resize(w);

    std::vector<const char*> keys(w);
    std::vector<size_t> lens(w);
    std::vector<int> vals(w);
    for (size_t i = 0; i < w; ++i) {
      keys[i] = kv[i].first.c_str();
      lens[i] = kv[i].first.size();
      vals[i] = kv[i].second;
    }
    Darts::DoubleArray da;
    if (da.build(w, keys.data(), lens.data(), vals.data()) != 0) {
      std::cerr << "Darts build failed\n";
      return 1;
    }
    GramHeader hdr{};
    std::strncpy(hdr.format, "Rime::Grammar/1.0", 31);
    hdr.db_checksum = 0;
    hdr.double_array_size = static_cast<uint32_t>(da.size());
    hdr.array_offset_rel = 4;
    std::ofstream fout(argv[3], std::ios::binary);
    if (!fout) return 1;
    fout.write(reinterpret_cast<const char*>(&hdr), sizeof(hdr));
    fout.write(reinterpret_cast<const char*>(da.array()), da.total_size());
    fout.close();
    if (!fout) { std::cerr << "Failed to write " << argv[3] << "\n"; return 1; }
    double mib = (sizeof(hdr) + da.total_size()) / (1024.0 * 1024.0);
    std::cerr << "Built " << argv[3] << " | keys=" << w << " | units=" << da.size()
              << " | size=" << mib << " MiB\n";
    return 0;
  }

  if (cmd == "dump" && argc >= 4) {
    std::vector<char> buf;
    Darts::DoubleArray da;
    if (!load_gram(argv[2], buf, da)) { std::cerr << "Failed to load " << argv[2] << "\n"; return 1; }
    std::ofstream fout(argv[3]);
    if (!fout) return 1;
    struct Frame { size_t pos; int next_b; };
    std::vector<Frame> st = {{0, 1}};
    std::string cur, utf8;
    size_t cnt = 0;
    while (!st.empty()) {
      auto& top = st.back();
      bool moved = false;
      while (top.next_b < 256) {
        char ch = static_cast<char>(top.next_b++);
        size_t npos = top.pos, kpos = 0;
        int res = da.traverse(&ch, npos, kpos, 1);
        if (res != -2) {
          cur.push_back(ch);
          if (res >= 0 && decode_key(cur, utf8)) {
            fout << utf8 << "\t" << res << "\n";
            ++cnt;
          }
          st.push_back({npos, 1});
          moved = true;
          break;
        }
      }
      if (!moved) {
        st.pop_back();
        if (!cur.empty()) cur.pop_back();
      }
    }
    fout.close();
    if (!fout) { std::cerr << "Failed to write " << argv[3] << "\n"; return 1; }
    std::cerr << "Dumped " << cnt << " keys from " << argv[2] << "\n";
    return 0;
  }

  if (cmd == "query" && argc >= 4) {
    std::vector<char> buf;
    Darts::DoubleArray da;
    if (!load_gram(argv[2], buf, da)) return 1;
    for (int i = 3; i < argc; ++i) {
      std::string enc = encode_key(argv[i]);
      int v = da.exactMatchSearch<int>(enc.c_str(), enc.size());
      std::cout << argv[i] << "\t" << v << "\n";
    }
    return 0;
  }

  return 1;
}
