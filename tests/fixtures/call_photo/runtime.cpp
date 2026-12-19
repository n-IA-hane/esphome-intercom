// Host boundaries for the real CallPhoto component. Use the actual directory record, stream helpers and HTTP parser.
#include <algorithm>
#include <cassert>
#include <cstdlib>
#include <cstring>
#include <functional>
#include <vector>
#define USE_ESP32
#define USE_ESPHOME_VOIP_REGISTRATION
#define USE_ESPHOME_VOIP_CONTACT_METADATA
#ifndef LDAP_ONLY
#define USE_ESPHOME_VOIP_CALLER_IMAGES
#endif
#ifndef SIP_ONLY
#define USE_ESPHOME_VOIP_CONTACT_PHOTO
#endif
#include "esphome/components/phone_client/net_stream.h"
#include "esphome/components/voip_stack/phonebook.h"

struct TestStream : esphome::phone_client::Stream {
  std::string reply, sent;
  std::function<void()> during_read;
  int connections{0};
  bool connected{false};
  bool connect(const std::string &host, uint16_t port, uint32_t, bool tls) {
    assert(!connected);
    assert((host == "pbx.example" && port == 8123 && !tls) ||
           (host == "pictures.example" && port == 8443 && tls));
    ++connections;
    sent.clear();
    return connected = true;
  }
  int read(uint8_t *data, size_t length, uint32_t) override {
    if (during_read) {
      auto run = std::move(during_read);
      during_read = {};
      run();
    }
    // Let even a cancelled request return bytes that were already in flight.
    const auto count = std::min({length, reply.size(), size_t{7}});
    std::memcpy(data, reply.data(), count);
    reply.erase(0, count);
    return count;
  }
  int write(const uint8_t *data, size_t length, uint32_t) override {
    sent.append(reinterpret_cast<const char *>(data), length);
    return length;
  }
  void close() override { connected = false; }
  void interrupt() override {}
};

namespace esphome::phone_client {
struct WorkerComponent {
  TestStream stream_;
  std::atomic<uint32_t> generation_{1};
  std::atomic<bool> shutdown_{false};
  bool loop_enabled{false};
  virtual void setup() = 0;
  virtual float get_setup_priority() const = 0;
  virtual void loop() = 0;
  virtual void worker_run_() = 0;
  bool setup_worker_(const char *) { return true; }
  void wake_worker_() {}
  void notify_main_() {}
  void enable_loop() { loop_enabled = true; }
  void disable_loop() { loop_enabled = false; }
  void lock_() {}
  void unlock_() {}
  bool is_failed() const { return false; }
};
}  // namespace esphome::phone_client

namespace esphome::switch_ {
struct Switch {
  bool state{true};
  std::function<void(bool)> changed;
  void add_on_state_callback(std::function<void(bool)> callback) { changed = callback; }
  void set(bool enabled) { state = enabled; changed(enabled); }
};
}  // namespace esphome::switch_

namespace esphome::voip_stack {
struct SipAccountSnapshot { struct { std::string registrar; } config; };
struct VoipStack {
  bool active{true}, video{false};
  ContactEntry *peer{};
  std::string url, host;
  const std::string &get_incoming_photo_url() const { return url; }
  const std::string &get_incoming_photo_host() const { return host; }
  bool is_active() const { return active; }
  bool is_video_active() const { return video; }
  ContactEntry *get_active_peer_contact() const { return peer; }
  std::string_view get_contact_account_view(const ContactEntry &c) const { return c.account_id; }
  bool get_account_snapshot(const std::string &id, SipAccountSnapshot *out) {
    out->config.registrar = "pbx.example";
    return id == "lab";
  }
};
}  // namespace esphome::voip_stack

namespace esphome::setup_priority { constexpr float LATE = 0; }
constexpr int MALLOC_CAP_SPIRAM = 1, MALLOC_CAP_8BIT = 2;
size_t bytes_live = 0;
void *heap_caps_malloc(size_t size, int caps) {
  assert(caps == (MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
  ++bytes_live;
  return std::malloc(size);
}
void heap_caps_free(void *p) { --bytes_live; std::free(p); }
constexpr int ESP_OK = 0, JPEG_IMAGE_FORMAT_RGB565 = 1;
struct esp_jpeg_image_cfg_t {
  uint8_t *indata, *outbuf;
  size_t indata_size, outbuf_size;
  int out_format;
};
struct esp_jpeg_image_output_t { int width, height; size_t output_len; };
int esp_jpeg_get_image_info(esp_jpeg_image_cfg_t *cfg, esp_jpeg_image_output_t *info) {
  *info = {cfg->indata[2] == 'X' ? 257 : 256, 256, 256 * 256 * 2};
  return ESP_OK;
}
int esp_jpeg_decode(esp_jpeg_image_cfg_t *cfg, esp_jpeg_image_output_t *) {
  assert(cfg->outbuf_size == 256 * 256 * 2 && cfg->out_format == JPEG_IMAGE_FORMAT_RGB565);
  std::memset(cfg->outbuf, cfg->indata[2], cfg->outbuf_size);
  return cfg->indata[2] == '!' ? -1 : ESP_OK;
}

#ifdef CALL_PHOTO_REAL_LVGL
#include "lvgl.h"
#include "esphome/components/lvgl_visibility/visibility_policy.h"
namespace esphome::lvgl_visibility { using LvglVisibility = VisibilityPolicy; }
#else
constexpr int LV_IMAGE_HEADER_MAGIC = 1, LV_COLOR_FORMAT_RGB565 = 2, LV_IMAGE_ALIGN_COVER = 3;
constexpr int LV_EVENT_SCREEN_LOAD_START = 1;
constexpr int LV_PART_MAIN = 0, LV_OPA_50 = 127;
using lv_color_t = uint32_t;
constexpr int lv_label_class = 1;
struct lv_event_t;
struct lv_obj_t {
  lv_obj_t *parent{};
  bool hidden{false}, cover{false}, behind{false};
  int width{0}, height{0}, tint{0};
  lv_obj_t *status{};
  lv_color_t color{};
  void (*load_start)(lv_event_t *){};
  void *context{};
};
struct lv_event_t { lv_obj_t *screen; };
lv_obj_t *lv_obj_get_screen(lv_obj_t *obj) {
  while (obj->parent) obj = obj->parent;
  return obj;
}
bool lv_obj_is_hidden(lv_obj_t *obj) { return obj->hidden; }
void lv_obj_add_event_cb(lv_obj_t *obj, void (*callback)(lv_event_t *), int code, void *data) {
  assert(code == LV_EVENT_SCREEN_LOAD_START && !obj->load_start);
  obj->load_start = callback;
  obj->context = data;
}
lv_obj_t *lv_event_get_target_obj(lv_event_t *event) { return event->screen; }
void *lv_event_get_user_data(lv_event_t *event) { return event->screen->context; }
struct lv_image_dsc_t {
  struct { int magic, cf, w, h, stride; } header;
  size_t data_size;
  const uint8_t *data;
};
lv_obj_t *shown = nullptr;
char pixel;
lv_obj_t *lv_image_create(lv_obj_t *parent) { assert(!shown); return shown = new lv_obj_t{parent}; }
void lv_obj_delete(lv_obj_t *obj) { assert(obj == shown); delete obj; shown = nullptr; }
void lv_image_cache_drop(const void *) {}
void lv_image_set_src(lv_obj_t *, const lv_image_dsc_t *image) {
  assert(image->header.w == 256 && image->header.h == 256 && image->header.stride == 512);
  pixel = *image->data;
}
int lv_pct(int value) { return value; }
int lv_color_black() { return 0; }
lv_color_t lv_color_hex(uint32_t color) { return color; }
bool lv_color_eq(lv_color_t a, lv_color_t b) { return a == b; }
size_t lv_obj_get_child_count(lv_obj_t *parent) { return parent->status != nullptr; }
lv_obj_t *lv_obj_get_child(lv_obj_t *parent, size_t) { return parent->status; }
bool lv_obj_check_type(lv_obj_t *, const int *type) { return *type == lv_label_class; }
lv_color_t lv_obj_get_style_text_color(lv_obj_t *part, int) { return part->color; }
void lv_obj_set_style_text_color(lv_obj_t *part, lv_color_t color, int) { part->color = color; }
void lv_obj_set_size(lv_obj_t *obj, int w, int h) { obj->width = w; obj->height = h; }
void lv_image_set_inner_align(lv_obj_t *obj, int align) { obj->cover = align == LV_IMAGE_ALIGN_COVER; }
void lv_obj_move_to_index(lv_obj_t *obj, int index) { obj->behind = index == 0; }
void lv_obj_center(lv_obj_t *) {}
void lv_obj_set_style_image_recolor(lv_obj_t *, int color, int) { assert(color == 0); }
void lv_obj_set_style_image_recolor_opa(lv_obj_t *obj, int opacity, int) { obj->tint = opacity; }
void lv_obj_set_floating(lv_obj_t *, bool enabled) { assert(enabled); }
void lv_obj_set_clickable(lv_obj_t *, bool enabled) { assert(!enabled); }
void lv_obj_set_scrollable(lv_obj_t *, bool enabled) { assert(!enabled); }
lv_obj_t *lv_obj_get_parent(lv_obj_t *obj) { return obj->parent; }
void lv_obj_set_parent(lv_obj_t *obj, lv_obj_t *parent) { obj->parent = parent; }
namespace esphome::lvgl_visibility {
struct LvglVisibility {
  lv_obj_t *active{};
  bool transitioning{false};
  bool is_transitioning() const { return transitioning; }
  bool is_visible(lv_obj_t *label) const {
    if (transitioning || (active && lv_obj_get_screen(label) != active)) return false;
    for (auto *obj = label; obj; obj = obj->parent)
      if (obj->hidden) return false;
    return true;
  }
};
}
#endif

#include "esphome/components/call_photo/call_photo.cpp"

using namespace esphome;
struct View : call_photo::CallPhoto {
  void receive(std::string reply) {
    stream_.reply = std::move(reply);
    worker_run_();
    assert(!stream_.connected);
  }
};
std::string jpeg(char marker) {
  return std::string("HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\n\xff\xd8") + marker + "\xff\xd9";
}

struct Incoming : View {
  voip_stack::VoipStack phone;
  switch_::Switch enabled;
  lvgl_visibility::LvglVisibility visibility;
#ifndef USE_ESPHOME_VOIP_CALLER_IMAGES
  voip_stack::ContactEntry entry;
#endif

  void ring() {
    set_visibility(&visibility);
    set_phone(&phone);
    set_receive_switch(&enabled);
    setup();
#ifdef USE_ESPHOME_VOIP_CALLER_IMAGES
    phone.host = "pbx.example";
    phone.url = "http://pbx.example:8123/api/voip_stack/contact_photo/" + std::string(43, 'D') +
                "/" + std::string(40, 'b') + ".jpg";
#else
    entry.origin = voip_stack::ContactOrigin::LDAP;
    entry.account_id = "lab";
    entry.id = "living";
    entry.photo_url = "http://pbx.example:8123/portrait.jpg";
    phone.peer = &entry;
#endif
    request(true);
    loop();
    receive(jpeg('A'));
    loop();
  }

  void end() {
    phone.active = false;
    request(true);
    loop();
    assert(!bytes_live && stream_.connections == 1);
  }
};

#ifdef CALL_PHOTO_REAL_LVGL
int main() {
  lv_init();
  auto *display = lv_display_create(360, 360);
  lv_display_set_color_format(display, LV_COLOR_FORMAT_RGB565);
  uint16_t rows[360 * 20];
  static int center;
  lv_display_set_buffers(display, rows, nullptr, sizeof(rows), LV_DISPLAY_RENDER_MODE_PARTIAL);
  lv_display_set_flush_cb(display, [](lv_display_t *d, const lv_area_t *area, uint8_t *data) {
    if (area->x1 <= 180 && area->x2 >= 180 && area->y1 <= 180 && area->y2 >= 180) {
      const auto offset = (180 - area->y1) * lv_area_get_width(area) + 180 - area->x1;
      center = reinterpret_cast<const uint16_t *>(data)[offset];
    }
    lv_display_flush_ready(d);
  });
  auto *ringing = lv_display_get_screen_active(display), *connected = lv_obj_create(nullptr);
  lv_obj_set_style_bg_color(ringing, lv_color_hex(0x000088), 0);
  lv_obj_set_style_bg_color(connected, lv_color_hex(0x008800), 0);
  Incoming view;
  for (auto *screen : {ringing, connected}) {
    auto *peer = lv_label_create(screen);
    lv_label_set_text(peer, "Caller");
    view.add_peer_label(peer);
    view.visibility.add_root(screen);
  }
  view.visibility.set_on_change([](void *data) { static_cast<Incoming *>(data)->request(); }, &view);
  view.visibility.attach(display);
  view.ring();
  lv_refr_now(display);
  const int portrait = center;
  assert(portrait & 0xf800);  // Both solid page backgrounds have no red component.
  center = -1;
  view.request();
  lv_screen_load(connected);
  lv_refr_now(display);  // The new page must be ready before the next component loop.
  assert(center == portrait);
  view.loop();
  lv_refr_now(display);
  assert(center == portrait && view.stream_.connections == 1);
  view.end();
  lv_refr_now(display);
  assert(center == lv_color_to_u16(lv_color_hex(0x008800)));
  view.visibility.detach();
  lv_display_delete(display);
  lv_deinit();
}
#else
enum class Answer { DIRECT, ANIMATED, DISABLED, VIDEO, ENDED, NEW_CALL, CHANGED, HIDDEN };

void answer(Answer mode) {
  Incoming view;
  lv_obj_t ringing{}, caller{&ringing}, connected{}, panel{&connected}, peer{&panel}, status{&panel};
  status.color = 0x0000ff;
  panel.status = &status;
  view.visibility.active = &ringing;
  view.add_peer_label(&caller);
  view.add_peer_label(&peer);
  view.ring();
  assert(shown && shown->parent == &ringing && pixel == 'A');
  auto *original = shown;
  view.request();  // on_in_call
  view.visibility.transitioning = true;
  if (mode == Answer::ANIMATED) {
    view.loop();  // An unload can precede the next screen's load by a full loop.
    assert(shown == original && bytes_live == 1);
  }
  if (mode == Answer::DISABLED) view.enabled.set(false);
  if (mode == Answer::VIDEO) view.phone.video = true;
  if (mode == Answer::ENDED) view.phone.active = false;
  if (mode == Answer::NEW_CALL) view.request(true);
  if (mode == Answer::HIDDEN) panel.hidden = true;
  if (mode == Answer::CHANGED) {
#ifdef USE_ESPHOME_VOIP_CALLER_IMAGES
    view.phone.url[view.phone.url.size() - 5] = 'a';
#else
    view.entry.id = "office";  // A different directory entry can have the same photo URL.
#endif
  }
  // LVGL can draw the answered screen before ESPHome runs the scheduled loop.
  lv_event_t load{&connected};
  assert(connected.load_start);
  connected.load_start(&load);
  view.visibility.active = &connected;
  if (mode == Answer::DIRECT || mode == Answer::ANIMATED) {
    assert(shown && shown == original && shown->parent == &panel && shown->behind);
    assert(status.color == 0xd9f3ff && pixel == 'A' && bytes_live == 1);
    if (mode == Answer::ANIMATED) {
      view.request();
      view.loop();
      assert(shown == original && bytes_live == 1);
    }
    view.visibility.transitioning = false;
    view.request();
    view.loop();
    view.receive(jpeg('B'));
    assert(shown == original && pixel == 'A');
  } else {
    assert(!shown && !bytes_live && status.color == 0x0000ff);
  }
  view.end();
  assert(!shown && status.color == 0x0000ff);
}

// Exercise the exact request() used by both YAML video hooks, including the scheduled loop pass.
void video_cycle(View &view, voip_stack::VoipStack &phone) {
  const int before = view.stream_.connections;
  phone.video = true;
  view.request();
  assert(view.loop_enabled);
  view.loop();
  assert(!view.loop_enabled && !shown && !bytes_live);
  view.receive(jpeg('V'));
  assert(view.stream_.connections == before);
  phone.video = false;
  view.request();
  assert(view.loop_enabled);
  view.loop();
  assert(!view.loop_enabled && !shown && !bytes_live);
}

int main() {
  for (auto mode : {Answer::DIRECT, Answer::ANIMATED, Answer::DISABLED, Answer::VIDEO,
                    Answer::ENDED, Answer::NEW_CALL, Answer::CHANGED, Answer::HIDDEN})
    answer(mode);
  const std::string origin = "http://pbx.example:8123";
  call_photo::Request request;
  for (auto bad : {"http://pbx.example:81230/other", "http://pbx.example:8123@other.example/photo",
                   "http://pbx.example:8123/p\r\nX: abc", "http://pbx.example:8123/p#other",
                   "https://pbx.example:8123/other", "http://pbx.example:8123/file name"})
    assert(!call_photo::make_request(bad, origin, request));

  View view;
  voip_stack::VoipStack phone;
  lvgl_visibility::LvglVisibility visibility;
  lv_obj_t panel{}, name{&panel}, connected{}, other{&connected, true};
  lv_obj_t status{&connected};
  status.color = 0x0000ff;
  connected.status = &status;
  switch_::Switch receive;
  view.add_peer_label(&name);
  view.add_peer_label(&other);
  view.set_visibility(&visibility);
  view.set_phone(&phone);
  view.set_receive_switch(&receive);
  view.setup();
#ifdef USE_ESPHOME_VOIP_CONTACT_PHOTO
  voip_stack::ContactEntry caller;
  phone.peer = &caller;
  caller.account_id = "lab";
  caller.id = "living";
  caller.photo_url = origin + "/any/path/portrait.jpg?size=256";
  view.loop();
  view.receive(jpeg('A'));
  assert(view.stream_.connections == 0);  // Only a directory record can supply the image.
  caller.origin = voip_stack::ContactOrigin::LDAP;
  view.loop();
  assert(view.stream_.connections == 0 && !shown);  // The main loop does no network I/O.
  view.receive(jpeg('A'));
  assert(!shown);
  view.loop();
  assert(shown && pixel == 'A' && bytes_live == 1);
  assert(shown->cover && shown->behind && shown->width > 100 && shown->height > 100);
  assert(shown->tint == LV_OPA_50 && name.width == 0 && name.height == 0);
  assert(view.stream_.sent.find("GET /any/path/portrait.jpg?size=256 HTTP/1.1\r\nHost: pbx.example:8123\r\n") == 0);
  assert(view.stream_.sent.find("Authorization") == std::string::npos);
  view.loop();
  assert(view.stream_.connections == 1);

  caller.photo_url = origin + "/new";
  view.loop();
  assert(!shown && !bytes_live);
  view.stream_.during_read = [&]() { caller.id = "office"; view.loop(); };
  view.receive(jpeg('B'));
  view.loop();
  assert(!shown && !bytes_live);
  view.receive(jpeg('C'));
  video_cycle(view, phone);  // A late worker completion must never cover the video.
  view.receive(jpeg('D'));
  view.loop();
  assert(shown && pixel == 'D');
  name.hidden = true;
  view.loop();
  assert(!shown && !bytes_live);
  name.hidden = false;
  view.loop();
  view.receive(jpeg('E'));
  view.request(true);  // New call, same peer and same URL.
  view.loop();
  assert(!shown && !bytes_live);
  view.receive(jpeg('F'));
  phone.active = false;
  view.loop();
  assert(!shown && !bytes_live);

  phone.active = true;
  view.set_origin("https://pictures.example:8443");
  view.loop();
  view.receive(jpeg('G'));
  assert(!shown && !bytes_live);
  caller.photo_url = "https://pictures.example:8443/image";
  for (auto reply : {std::string("HTTP/1.1 302 Found\r\nLocation: https://other.example/\r\n\r\n"),
                     std::string("HTTP/1.1 200 OK\r\nContent-Length: 10000000\r\n\r\n"),
                     jpeg('X'), jpeg('!'), jpeg('I').substr(0, 40)}) {
    view.request(true);
    view.loop();
    view.receive(reply);
    view.loop();
    assert(!shown && !bytes_live);
  }
  view.request(true);
  view.loop();
  view.receive("HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\n\xff\xd8Z\xff\xd9\r\n0\r\n\r\n");
  view.loop();
  assert(shown && pixel == 'Z');
  phone.peer = nullptr;
  view.loop();
  assert(!shown && !bytes_live);

  view.set_origin("");
  phone.peer = &caller;
  caller.photo_url = origin + "/stock";
#endif

#ifdef USE_ESPHOME_VOIP_CALLER_IMAGES
  // The explicitly supplied caller image works without any LDAP provider and takes priority over an LDAP row.
  const std::string path = "/api/voip_stack/contact_photo/" + std::string(43, 'D') + "/" +
                           std::string(40, 'b') + ".jpg";
  const int before = view.stream_.connections;
  phone.host = "pbx.example";
  for (const auto &invalid : {std::string("/person"), path + "?other", path + "#fragment",
                              path.substr(1), path.substr(0, path.size() - 1)}) {
    phone.url = origin + invalid;
    view.loop();
    view.receive(jpeg('U'));
    assert(view.stream_.connections == before && !shown);
  }
  phone.url = origin + path;
  phone.host = "other.example";
  view.loop();
  view.receive(jpeg('U'));
  assert(view.stream_.connections == before && !shown);
  phone.host = "pbx.example";
  view.loop();
  view.receive(jpeg('S'));
  view.loop();
  assert(shown && pixel == 'S' && shown->parent == &panel);
  assert(view.stream_.sent.find("GET " + path + " ") == 0);
  name.hidden = true;
  other.hidden = false;
  view.loop();
  assert(shown && shown->parent == &connected && shown->behind && view.stream_.connections == before + 1);
  assert(status.color == 0xd9f3ff);
  receive.set(false);
  assert(!shown && !bytes_live);
  assert(status.color == 0x0000ff);
  view.loop();
  view.receive(jpeg('T'));
  assert(view.stream_.connections == before + 1);
  receive.set(true);
  view.loop();
  view.stream_.during_read = [&]() { receive.set(false); };
  view.receive(jpeg('T'));
  view.loop();
  assert(!shown && !bytes_live);
  receive.set(true);
  view.loop();
  view.receive(jpeg('R'));
  view.loop();
  assert(shown && pixel == 'R');
  video_cycle(view, phone);  // A visible background is retired until video ends.
  assert(status.color == 0x0000ff);
  view.receive(jpeg('B'));
  view.loop();
  assert(shown && pixel == 'B' && status.color == 0xd9f3ff);
  video_cycle(view, phone);
  view.receive(jpeg('U'));
  phone.url.clear();
  phone.peer = nullptr;
  view.loop();
  assert(!shown && !bytes_live);
#endif
}
#endif
