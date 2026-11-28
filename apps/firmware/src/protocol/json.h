// Minimal strict JSON for the device protocol, plus the canonical serialiser.
//
// Canonical form must match packages/core (`json.dumps(sort_keys=True, separators=(",", ":"),
// ensure_ascii=False)`): keys sorted by UTF-8 bytes, no whitespace, non-ASCII written as raw
// UTF-8, and only `"`, `\` and control characters escaped. Numbers are integers only: the
// command envelope has no floats, and refusing them removes a whole class of formatting
// disagreements between C++ and Python.
#pragma once

#include <cstdint>
#include <string>
#include <utility>
#include <vector>

namespace vp {

struct Json {
  enum class Type { Null, Bool, Int, String, Array, Object };
  Type type = Type::Null;
  bool b = false;
  int64_t i = 0;
  std::string s;
  std::vector<Json> a;
  std::vector<std::pair<std::string, Json>> o;

  static Json null() { return Json(); }
  static Json boolean(bool v) { Json j; j.type = Type::Bool; j.b = v; return j; }
  static Json integer(int64_t v) { Json j; j.type = Type::Int; j.i = v; return j; }
  static Json string(const std::string& v) { Json j; j.type = Type::String; j.s = v; return j; }
  static Json object() { Json j; j.type = Type::Object; return j; }
  static Json array() { Json j; j.type = Type::Array; return j; }

  // Object helpers. `set` replaces an existing key.
  const Json* find(const std::string& key) const;
  void set(const std::string& key, Json value);
  bool erase(const std::string& key);
};

// Parses strict JSON (no trailing data, no duplicate keys, max depth 8, no floats).
bool parse_json(const std::string& text, Json& out);
std::string canonical_json(const Json& value);

}  // namespace vp
