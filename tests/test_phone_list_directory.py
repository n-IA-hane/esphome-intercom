"""Browse a remote directory without adding entries to the quick dial book."""

import os
from pathlib import Path
import subprocess
import sys

from esphome import yaml_util
from esphome.core import Lambda
import pytest

from tests.native_profile import by_id, profile, text
from tests.test_phone_list_view import list_config


pytestmark = [pytest.mark.architecture, pytest.mark.timeout(480)]
BOX = "full-experience/single-bus/waveshare-s3-touch-lcd-1.85c-box-v2-full-afe.yaml"
LANDSCAPE = "full-experience/single-bus/waveshare-p4-touch-full-afe-landscape-videophone-jpeg.yaml"


@pytest.mark.parametrize("name", [BOX, LANDSCAPE])
def test_display_directory_uses_the_existing_phone_list(name):
    config = profile(name)
    # --no-defaults preserves the package option before provider validation.
    assert config["ldap_directory"]["browse"] == "auto"
    assert config["ldap_directory"]["managed_by_ha"] is True
    assert "id(contacts_list_view).request_directory_refresh()" in text(config["ldap_directory"]["on_browse_change"])
    assert "id(contacts_list_view).set_directory(id(phone_directory))" in text(config["esphome"]["on_boot"])
    action = text(by_id(config["phone_list_view"], "contacts_list_view")["on_select"])
    assert action.index("is_idle()") < action.index("select_directory(") < action.index("call_contact(")


def test_directory_opt_out_keeps_quick_dial_and_headless_profiles_unmodified():
    config = profile(BOX, phonebook_browse=False)
    assert not config["ldap_directory"].get("browse")
    assert "on_browse_change" not in config["ldap_directory"]
    assert "select_directory(" not in text(config["phone_list_view"])
    assert "call_contact(" in text(config["phone_list_view"])
    headless = profile("full-experience/single-bus/waveshare-s3-full-afe.yaml")
    assert not headless["ldap_directory"].get("browse")
    assert "phone_list_view" not in headless


# The host supplies only the asynchronous LDAP producer and phone commands.
# Row ordering, actions, lifetime, scrolling and touch hit testing use production code.
DIRECTORY = r"""
#pragma once
#include <array>
#include <cassert>
#include <functional>
#include <string>
#include <string_view>
namespace esphome::voip_stack { enum class ContactKind { ESP, SIP_ACCOUNT, BROWSER, CONTACT, AUTOMATION, GROUP, SERVICE, MEDIA_PLAYER }; }
namespace esphome::ldap_directory {
struct Person {
  std::string name, number, id;
  voip_stack::ContactKind kind{voip_stack::ContactKind::CONTACT};
  std::string_view stable_id() const { return id; }
};
class LdapDirectory {
 public:
  bool available=false, open=false, busy=false, error=false;
  unsigned page=0, serial=0, calls=0;
  size_t count=0;
  std::string scope, selected;
  std::function<void()> changed;
  std::function<bool(int)> navigate;
  void set_navigation(std::function<bool(int)> fn) { navigate=fn; }
  struct Choice { std::string_view user, label; bool account; };
  size_t choice_count(size_t row) const { return row==(quick?0:1) ? 2 : 0; }
  std::string_view number_type="cell", sip_name="Daniele", extension="418";
  Choice choice(size_t row,size_t option) const {
    assert(row==(quick?0:1) && option<2);
    return option ? Choice{"+39001",number_type,false} : Choice{sip_name,extension,true};
  }
  size_t preferred=SIZE_MAX;
  size_t preferred_choice(size_t row) const { return row==1 ? preferred : SIZE_MAX; }
  size_t dialed=SIZE_MAX;
  std::array<Person,2> people{{{"Zulu","412","back"},{"Ada","413","next"}}};
  bool browse_available() const { return available; }
  bool quick=false, multiple_pickup=false;
  bool quick_choices_open() const { return quick; }
  void open_quick_choices(std::string_view id, std::string_view line) {
    if (!available || open || line!="desk" || (id!="back" && !(multiple_pickup && id=="pickup"))) return;
    people[0].id=id;
    quick=open=true; count=1;
    scope="quick:"+std::to_string(++serial); changed();
  }
  bool browsing() const { return open; }
  bool browse_busy() const { return busy; }
  bool browse_error() const { return error; }
  bool browse_has_previous() const { return page>0 && !busy; }
  bool browse_has_next() const { return page==0 && !busy && count>0; }
  std::string_view browse_scope() const { return scope; }
  size_t browse_count() const { return count; }
  const Person *browse_contact(size_t index) const { assert(index<count && !busy); return &people[index]; }
  void start(unsigned n) {
    page=n; open=busy=true; error=false; count=0;
    scope="ldap:"+std::to_string(++serial); changed();
  }
  void complete(size_t amount, bool failed=false) { count=amount; error=failed; busy=false; changed(); }
  void browse_open() { start(0); }
  void browse_close() { people[0].id="back"; quick=open=busy=false; count=0; scope.clear(); changed(); }
  void browse_previous() { assert(page==1); start(0); }
  void browse_next() { assert(page==0); start(1); }
  void browse_call(std::string_view id, std::string_view account, size_t option=SIZE_MAX) {
    dialed=option;
    assert(!busy && !error && account==scope);
    ++calls; selected=id; browse_close();
  }
};
}
namespace list_inputs {
inline esphome::ldap_directory::LdapDirectory directory;
inline std::array<std::string,64> names;
inline unsigned group_reads=0;
struct Phone {
  unsigned calls=0,pickups=0;
  bool idle=true;
  bool is_idle() const { return idle; }
  void call_contact(std::string_view id, std::string_view scope) {
    assert(id=="back" && scope=="desk"); ++calls;
  }
  void pickup_contact(std::string_view id, std::string_view scope) {
    assert(id=="pickup" && scope=="desk"); ++pickups;
  }
};
inline Phone phone;
}
"""

CHECK = r"""
using namespace list_inputs;
for(unsigned i=0;i<64;i++) names[i]="Quick "+std::to_string(163-i);
id(list_view).set_directory(&directory);
directory.changed=[](){id(list_view).request_directory_refresh();};
lv_screen_load(id(list_page)->obj);
esphome::ui_fixture::PointerProbe input(lv_display_get_default());
auto paint=[&](){id(list_view).refresh();lv_refr_now(nullptr);};
auto slot=[&](unsigned i){return lv_obj_get_child(id(rows),i+1);};
auto label=[&](unsigned i) {return std::string(lv_label_get_text(lv_obj_get_child(slot(i),1)));};
auto press=[&](unsigned i) {
  lv_area_t box; lv_obj_get_coords(slot(i),&box);
  input.press((box.x1+box.x2)/2,(box.y1+box.y2)/2);
};
auto tap=[&](unsigned i){ press(i); input.release();paint(); };
auto hold=[&](unsigned i){ press(i); input.pump(850); input.release();paint(); };
auto field=[&](unsigned i,unsigned j){ return std::string(lv_label_get_text(lv_obj_get_child(slot(i),j))); };
paint();
assert(label(0)=="Quick 100");
directory.available=true;
directory.changed();paint();
assert(label(0)=="Phonebook" && label(1)=="Quick 100");
assert(lv_obj_get_child_count(id(rows))==10);
hold(2);assert(!directory.open);
directory.multiple_pickup=true;
hold(2);assert(directory.quick && phone.pickups==0 && directory.calls==0);
tap(0);assert(!directory.open && label(2)=="Quick 101");
hold(1);
assert(directory.quick && label(0)=="Zulu" && label(1)=="Daniele (418)" && label(2)=="+39001");
assert(phone.calls==0 && phone.pickups==0 && directory.calls==0);
tap(0);assert(!directory.open && label(1)=="Quick 100");
assert(phone.calls==0 && phone.pickups==0);
tap(1);tap(2);
assert(phone.calls==1 && phone.pickups==1);
lv_obj_scroll_to_y(id(rows),LV_COORD_MAX,LV_ANIM_OFF); paint();
bool found=false;
for(unsigned i=0;i<8;i++) found |= !lv_obj_has_flag(slot(i),LV_OBJ_FLAG_HIDDEN) && label(i)=="Quick 163";
assert(found);
directory.available=false;directory.changed();paint();
assert(lv_obj_get_scroll_y(id(rows))>2000);
directory.available=true;directory.changed();paint();
assert(lv_obj_get_scroll_y(id(rows))>2000);
lv_obj_scroll_to_y(id(rows),0,LV_ANIM_OFF);paint();input.pump();
phone.idle=false;tap(0);assert(!directory.open);
phone.idle=true;tap(0);assert(directory.open && directory.busy);
const auto reads=group_reads;
assert(label(0)=="Quick dial" && label(1)=="Loading...");
tap(1);assert(directory.calls==0);
directory.complete(2);paint();
assert(field(2,2)=="Choose a number" && field(2,0)=="\U000F01C3");
directory.people[0].kind=esphome::voip_stack::ContactKind::MEDIA_PLAYER;
paint();assert(field(1,0)=="\U000F04C3");
directory.people[0].kind=esphome::voip_stack::ContactKind::CONTACT;
paint();assert(field(1,0)=="\U000F011C");
assert(label(1)=="Zulu" && label(2)=="Ada" && label(3)=="Next page");
press(1);
directory.browse_next(); directory.complete(2); paint();
input.release();assert(directory.calls==0);
assert(label(1)=="Previous page" && label(2)=="Zulu");
tap(1);assert(directory.page==0 && directory.busy);
directory.complete(2);paint();tap(3);assert(directory.page==1);
directory.complete(0,true);paint();assert(label(1)=="Try again");
tap(1);assert(directory.page==0 && directory.busy);
directory.complete(0);paint();assert(label(1)=="No entries");
assert(group_reads==reads);
tap(0);assert(label(0)=="Phonebook" && label(1)=="Quick 100");
tap(0);directory.complete(2);paint();tap(1);
assert(directory.calls==1 && directory.selected=="back" && !directory.open);
assert(!directory.navigate(1));
tap(0);directory.complete(2);paint();tap(2);
assert(directory.calls==1 && label(0)=="Ada" && label(1)=="Daniele (418)" && label(2)=="+39001");
tap(0);assert(label(2)=="Ada");tap(2);tap(1);
assert(directory.calls==2 && directory.selected=="next" && directory.dialed==0);
tap(0);directory.complete(2);paint();
for(int step:{-1,-1,0,1,0}) {assert(directory.navigate(step));paint();}
assert(directory.calls==3 && directory.selected=="next" && directory.dialed==1);
directory.preferred=0;
tap(0);directory.complete(2);paint();
assert(field(2,2)=="418");
directory.sip_name="Ada";directory.extension="";paint();
assert(field(2,2)=="SIP");
directory.sip_name="Daniele";paint();assert(field(2,2)=="Daniele");
directory.extension="418";directory.preferred=1;paint();
assert(field(2,0)=="\U000F01C3" && field(2,2)=="+39001" && field(2,3)=="\U000F0142");
hold(1);assert(directory.calls==3 && label(2)=="Ada");
tap(2);assert(directory.calls==4 && directory.dialed==1 && !directory.open);
tap(0);directory.complete(2);paint();
hold(2);assert(directory.calls==4 && label(0)=="Ada" && field(2,3)=="\U000F04CE");
assert(field(1,0)=="\U000F01C3" && field(1,2)=="SIP" && field(1,3)=="\U000F03F2");
assert(field(2,0)=="\U000F011C" && field(2,2)=="Mobile");
directory.number_type="work";paint();assert(field(2,0)=="\U000F00D6" && field(2,2)=="Work");
directory.number_type="home";paint();assert(field(2,0)=="\U000F02DC" && field(2,2)=="Home");
directory.number_type="fax";paint();assert(field(2,0)=="\U000F0212" && field(2,2)=="Fax");
directory.number_type="other";paint();assert(field(2,0)=="\U000F03F2" && field(2,2)=="Other");
directory.number_type="cell";
tap(1);assert(directory.calls==5 && directory.dialed==0 && !directory.open);
tap(0);directory.complete(2);paint();
for(int step:{-1,-1,0}) {assert(directory.navigate(step));paint();}
assert(directory.calls==5 && label(0)=="Ada");
tap(2);assert(directory.calls==6 && directory.dialed==1);
assert(phone.calls==1 && phone.pickups==1);
hold(1);assert(directory.quick && directory.calls==6);
tap(2);assert(directory.calls==7 && directory.selected=="back" && directory.dialed==1);
hold(1);assert(directory.quick);
press(1);directory.browse_close();paint();input.release();
assert(directory.calls==7 && phone.calls==1 && phone.pickups==1);
tap(0);
lv_screen_load(id(blank_page)->obj);lv_refr_now(nullptr);
assert(!directory.open);
printf("DIRECTORY_LIST quick=64 paging=pass stale=pass dispatch=pass unload=pass\n");
::exit(0);
"""


def test_browse_remote_pages_through_the_real_lvgl_pool(tmp_path):
    production = profile(BOX)
    shipped = by_id(production["phone_list_view"], "contacts_list_view")
    build = Path(os.environ.get("PHONE_LIST_HOST_BUILD", str(tmp_path / "host"))).resolve()
    build.mkdir(parents=True, exist_ok=True)
    inputs = tmp_path / "inputs"
    source = inputs / "esphome/components/ldap_directory/ldap_directory.h"
    source.parent.mkdir(parents=True)
    source.write_text(DIRECTORY)
    config = list_config(360, build, tmp_path)
    config["esphome"]["build_flags"] = ["-DUSE_LDAP_DIRECTORY_BROWSE", "-I" + str(inputs)]
    config["esphome"]["includes"].append(str(source))
    config["esphome"]["on_boot"][0]["then"] = [{"lambda": Lambda(CHECK)}]
    config["font"] = [by_id(production["font"], "phone_list_icons")]
    selection = shipped["on_select"][0]["lambda"].replace("id(contacts_list_view)", "id(list_view)")
    view = config["phone_list_view"][0]
    view.update(
        icon_font="phone_list_icons",
        row_key=Lambda('return {list_inputs::names[index],list_inputs::names[index],"desk"};'),
        row_group=Lambda("++list_inputs::group_reads;return 0;"),
        render_row=Lambda("""
          row.set_scope("desk");
          row.set_id(index==63?"back":index==62?"pickup":list_inputs::names[index]);
          row.action=index==62?1:0;row.set_name(list_inputs::names[index]);
        """),
        on_select={"then": [{"lambda": Lambda(selection.replace("id(phone)", "list_inputs::phone"))}]},
    )
    yaml = build / "host.yaml"
    yaml.write_text(yaml_util.dump(config))
    result = subprocess.run([sys.executable, "-m", "esphome", "compile", str(yaml)],
                            capture_output=True, text=True, timeout=360)
    (tmp_path / "compile.log").write_text(result.stdout + result.stderr)
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    run = subprocess.run([build / "build/.pioenvs/phone-list-proof/program"],
                         capture_output=True, text=True, timeout=30, cwd=tmp_path)
    assert run.returncode == 0, (run.stdout + run.stderr)[-2400:]
    assert "DIRECTORY_LIST quick=64 paging=pass stale=pass dispatch=pass unload=pass" in run.stdout
