// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

#pragma once

#include "http_parser.h"
#include "esphome/components/phone_client/net_stream.h"
#include <cstring>
#include <string>
#include <string_view>

namespace esphome::call_photo {

// Use IDF's parser on the phone client's cancellable stream. The URL can carry a private
// photo token, so no HTTP client that logs its request line may see it.
struct Request {
  std::string host, wire;
  uint16_t port{0};
  bool tls{false};
};

#ifdef USE_ESPHOME_VOIP_CALLER_IMAGES
// Only the integration's single-photo resource is valid for an incoming SIP
// portrait. Optional LDAP links can target other paths on the configured origin.
inline bool person_photo_path(std::string_view path) {
  constexpr std::string_view prefix = "/api/voip_stack/contact_photo/";
  if (path.substr(0, prefix.size()) != prefix) return false;
  path.remove_prefix(prefix.size());
  constexpr size_t token = 43, id = 40;
  return path.size() == token + 1 + id + 4 && path[token] == '/' &&
         path.substr(token + 1 + id) == ".jpg" &&
         path.substr(0, token).find_first_not_of("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-") ==
             path.npos && path.substr(token + 1, id).find_first_not_of("0123456789abcdef") == path.npos;
}
#endif

inline bool make_request(std::string_view url, std::string_view origin, Request &out) {
  if (origin.empty() || url.size() > 512 || url.size() <= origin.size() ||
      url.substr(0, origin.size()) != origin || url[origin.size()] != '/') return false;
  for (const unsigned char ch : url)
    if (ch <= 32 || ch >= 127 || ch == '\\' || ch == '#') return false;
  http_parser_url parsed{};
  if (http_parser_parse_url(url.data(), url.size(), 0, &parsed) != 0 ||
      !(parsed.field_set & (1 << UF_HOST)) || (parsed.field_set & (1 << UF_USERINFO)) ||
      !(parsed.field_set & (1 << UF_PATH)) || parsed.field_data[UF_PATH].off != origin.size()) return false;
  out.tls = origin.substr(0, 8) == "https://";
  if (!out.tls && origin.substr(0, 7) != "http://") return false;
  out.host.assign(url.substr(parsed.field_data[UF_HOST].off, parsed.field_data[UF_HOST].len));
  out.port = parsed.field_set & (1 << UF_PORT) ? parsed.port : (out.tls ? 443 : 80);
  if (!out.port || out.host.empty()) return false;
  out.wire = "GET ";
  out.wire.append(url.substr(origin.size()));
  out.wire += " HTTP/1.1\r\nHost: ";
  out.wire.append(origin.substr(out.tls ? 8 : 7));
  out.wire += "\r\nAccept: image/jpeg\r\nConnection: close\r\n\r\n";
  return true;
}

constexpr size_t MAX_JPEG = 96 * 1024;
constexpr uint32_t TIMEOUT_MS = 2500;

struct Response {
  uint8_t *jpeg;
  size_t size{0};
  bool complete{false};

  static int headers(http_parser *parser) {
    // Never follow redirects. An unknown content length is bounded by the same body and wire limits.
    return parser->status_code == 200 && !parser->upgrade &&
           (parser->content_length == UINT64_MAX || parser->content_length <= MAX_JPEG) ? 0 : -1;
  }
  static int body(http_parser *parser, const char *data, size_t length) {
    auto &response = *static_cast<Response *>(parser->data);
    if (response.complete || length > MAX_JPEG - response.size) return -1;
    std::memcpy(response.jpeg + response.size, data, length);
    response.size += length;
    return 0;
  }
  static int finish(http_parser *parser) {
    static_cast<Response *>(parser->data)->complete = true;
    return 0;
  }
};

template<typename Current>
size_t receive_photo(phone_client::Stream &stream, const Request &request, uint8_t *jpeg,
                     uint64_t deadline, Current current) {
  auto remaining = [deadline]() -> uint32_t {
    const uint64_t now = phone_client::monotonic_ms();
    return now < deadline ? static_cast<uint32_t>(deadline - now) : 0;
  };
  if (!current() || !remaining() || !phone_client::write_all(stream, request.wire, remaining())) return 0;
  Response response{jpeg};
  http_parser parser{};
  http_parser_init(&parser, HTTP_RESPONSE);
  parser.data = &response;
  http_parser_settings settings{};
  settings.on_headers_complete = Response::headers;
  settings.on_body = Response::body;
  settings.on_message_complete = Response::finish;
  char chunk[1024];
  size_t budget = MAX_JPEG + 8192;
  while (current() && !response.complete) {
    const uint32_t wait = remaining();
    if (!wait) return 0;
    const int count = stream.read(reinterpret_cast<uint8_t *>(chunk), sizeof(chunk), wait);
    if (count < 0 || static_cast<size_t>(count) > budget) return 0;
    budget -= count;
    if (http_parser_execute(&parser, &settings, chunk, count) != static_cast<size_t>(count) ||
        HTTP_PARSER_ERRNO(&parser) != HPE_OK) return 0;
    if (!count) break;
  }
  return current() && response.complete ? response.size : 0;
}

}  // namespace esphome::call_photo
