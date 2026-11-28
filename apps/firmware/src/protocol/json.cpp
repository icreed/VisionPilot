#include "json.h"

#include <algorithm>

namespace vp {

const Json* Json::find(const std::string& key) const {
  for (const auto& kv : o)
    if (kv.first == key) return &kv.second;
  return nullptr;
}

void Json::set(const std::string& key, Json value) {
  type = Type::Object;
  for (auto& kv : o) {
    if (kv.first == key) {
      kv.second = std::move(value);
      return;
    }
  }
  o.emplace_back(key, std::move(value));
}

bool Json::erase(const std::string& key) {
  for (auto it = o.begin(); it != o.end(); ++it) {
    if (it->first == key) {
      o.erase(it);
      return true;
    }
  }
  return false;
}

namespace {

const int kMaxDepth = 8;

class Parser {
 public:
  explicit Parser(const std::string& t) : t_(t), p_(0) {}

  bool run(Json& out) {
    skip();
    if (!value(out, 0)) return false;
    skip();
    return p_ == t_.size();
  }

 private:
  const std::string& t_;
  size_t p_;

  void skip() {
    while (p_ < t_.size() && (t_[p_] == ' ' || t_[p_] == '\t' || t_[p_] == '\n' || t_[p_] == '\r')) p_++;
  }
  bool lit(const char* word) {
    size_t n = 0;
    while (word[n]) n++;
    if (t_.compare(p_, n, word) != 0) return false;
    p_ += n;
    return true;
  }

  bool value(Json& out, int depth) {
    if (depth > kMaxDepth || p_ >= t_.size()) return false;
    char c = t_[p_];
    if (c == '{') return object(out, depth);
    if (c == '[') return array(out, depth);
    if (c == '"') {
      out.type = Json::Type::String;
      return str(out.s);
    }
    if (c == 't') { out = Json::boolean(true); return lit("true"); }
    if (c == 'f') { out = Json::boolean(false); return lit("false"); }
    if (c == 'n') { out = Json::null(); return lit("null"); }
    return number(out);
  }

  bool number(Json& out) {
    size_t start = p_;
    bool neg = false;
    if (p_ < t_.size() && t_[p_] == '-') { neg = true; p_++; }
    size_t digits = p_;
    while (p_ < t_.size() && t_[p_] >= '0' && t_[p_] <= '9') p_++;
    size_t n = p_ - digits;
    if (n == 0 || n > 15) return false;
    if (t_[digits] == '0' && n > 1) return false;
    if (p_ < t_.size() && (t_[p_] == '.' || t_[p_] == 'e' || t_[p_] == 'E')) return false;
    int64_t v = 0;
    for (size_t k = digits; k < p_; k++) v = v * 10 + (t_[k] - '0');
    if (neg && v == 0) return false;  // "-0" has no integer canonical form in Python
    out = Json::integer(neg ? -v : v);
    (void)start;
    return true;
  }

  static void utf8(std::string& s, uint32_t cp) {
    if (cp < 0x80) s.push_back(char(cp));
    else if (cp < 0x800) { s.push_back(char(0xC0 | (cp >> 6))); s.push_back(char(0x80 | (cp & 0x3F))); }
    else if (cp < 0x10000) {
      s.push_back(char(0xE0 | (cp >> 12)));
      s.push_back(char(0x80 | ((cp >> 6) & 0x3F)));
      s.push_back(char(0x80 | (cp & 0x3F)));
    } else {
      s.push_back(char(0xF0 | (cp >> 18)));
      s.push_back(char(0x80 | ((cp >> 12) & 0x3F)));
      s.push_back(char(0x80 | ((cp >> 6) & 0x3F)));
      s.push_back(char(0x80 | (cp & 0x3F)));
    }
  }

  bool hex4(uint32_t& v) {
    if (p_ + 4 > t_.size()) return false;
    v = 0;
    for (int k = 0; k < 4; k++) {
      char c = t_[p_++];
      v <<= 4;
      if (c >= '0' && c <= '9') v |= uint32_t(c - '0');
      else if (c >= 'a' && c <= 'f') v |= uint32_t(c - 'a' + 10);
      else if (c >= 'A' && c <= 'F') v |= uint32_t(c - 'A' + 10);
      else return false;
    }
    return true;
  }

  bool str(std::string& out) {
    out.clear();
    p_++;  // opening quote
    while (p_ < t_.size()) {
      unsigned char c = (unsigned char)t_[p_++];
      if (c == '"') return true;
      if (c < 0x20) return false;
      if (c != '\\') { out.push_back(char(c)); continue; }
      if (p_ >= t_.size()) return false;
      char e = t_[p_++];
      switch (e) {
        case '"': out.push_back('"'); break;
        case '\\': out.push_back('\\'); break;
        case '/': out.push_back('/'); break;
        case 'b': out.push_back('\b'); break;
        case 'f': out.push_back('\f'); break;
        case 'n': out.push_back('\n'); break;
        case 'r': out.push_back('\r'); break;
        case 't': out.push_back('\t'); break;
        case 'u': {
          uint32_t cp;
          if (!hex4(cp)) return false;
          if (cp >= 0xD800 && cp < 0xDC00) {
            if (t_.compare(p_, 2, "\\u") != 0) return false;
            p_ += 2;
            uint32_t lo;
            if (!hex4(lo) || lo < 0xDC00 || lo > 0xDFFF) return false;
            cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00);
          } else if (cp >= 0xDC00 && cp <= 0xDFFF) {
            return false;
          }
          utf8(out, cp);
          break;
        }
        default: return false;
      }
    }
    return false;
  }

  bool array(Json& out, int depth) {
    out.type = Json::Type::Array;
    p_++;
    skip();
    if (p_ < t_.size() && t_[p_] == ']') { p_++; return true; }
    while (true) {
      Json item;
      skip();
      if (!value(item, depth + 1)) return false;
      out.a.push_back(std::move(item));
      skip();
      if (p_ >= t_.size()) return false;
      if (t_[p_] == ',') { p_++; continue; }
      if (t_[p_] == ']') { p_++; return true; }
      return false;
    }
  }

  bool object(Json& out, int depth) {
    out.type = Json::Type::Object;
    p_++;
    skip();
    if (p_ < t_.size() && t_[p_] == '}') { p_++; return true; }
    while (true) {
      skip();
      if (p_ >= t_.size() || t_[p_] != '"') return false;
      std::string key;
      if (!str(key)) return false;
      if (out.find(key) != nullptr) return false;  // duplicate keys are ambiguous, refuse
      skip();
      if (p_ >= t_.size() || t_[p_] != ':') return false;
      p_++;
      skip();
      Json item;
      if (!value(item, depth + 1)) return false;
      out.o.emplace_back(std::move(key), std::move(item));
      skip();
      if (p_ >= t_.size()) return false;
      if (t_[p_] == ',') { p_++; continue; }
      if (t_[p_] == '}') { p_++; return true; }
      return false;
    }
  }
};

void write_string(const std::string& s, std::string& out) {
  static const char* hex = "0123456789abcdef";
  out.push_back('"');
  for (unsigned char c : s) {
    switch (c) {
      case '"': out += "\\\""; break;
      case '\\': out += "\\\\"; break;
      case '\n': out += "\\n"; break;
      case '\r': out += "\\r"; break;
      case '\t': out += "\\t"; break;
      case '\b': out += "\\b"; break;
      case '\f': out += "\\f"; break;
      default:
        if (c < 0x20) {
          out += "\\u00";
          out.push_back(hex[c >> 4]);
          out.push_back(hex[c & 15]);
        } else {
          out.push_back(char(c));
        }
    }
  }
  out.push_back('"');
}

void write(const Json& v, std::string& out) {
  switch (v.type) {
    case Json::Type::Null: out += "null"; break;
    case Json::Type::Bool: out += v.b ? "true" : "false"; break;
    case Json::Type::Int: out += std::to_string(v.i); break;
    case Json::Type::String: write_string(v.s, out); break;
    case Json::Type::Array: {
      out.push_back('[');
      for (size_t k = 0; k < v.a.size(); k++) {
        if (k) out.push_back(',');
        write(v.a[k], out);
      }
      out.push_back(']');
      break;
    }
    case Json::Type::Object: {
      std::vector<const std::pair<std::string, Json>*> items;
      for (const auto& kv : v.o) items.push_back(&kv);
      std::sort(items.begin(), items.end(), [](const auto* x, const auto* y) { return x->first < y->first; });
      out.push_back('{');
      for (size_t k = 0; k < items.size(); k++) {
        if (k) out.push_back(',');
        write_string(items[k]->first, out);
        out.push_back(':');
        write(items[k]->second, out);
      }
      out.push_back('}');
      break;
    }
  }
}

}  // namespace

bool parse_json(const std::string& text, Json& out) {
  out = Json();
  Parser p(text);
  return p.run(out);
}

std::string canonical_json(const Json& value) {
  std::string out;
  write(value, out);
  return out;
}

}  // namespace vp
