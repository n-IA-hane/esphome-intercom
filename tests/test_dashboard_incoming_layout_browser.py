"""The incoming banner shares its actual width between caller and controls."""

import json

import pytest

from .test_dashboard_card_runtime import (
    dashboard_page as dashboard_page,
    install_native_phone_contract,
)

pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]


def incoming_video(page, width, peer):
    page.evaluate("""({width,peer})=>{
      if(!customElements.get('ha-icon')) customElements.define('ha-icon',class extends HTMLElement {
        connectedCallback(){this.style.cssText='display:inline-flex;width:var(--mdc-icon-size,24px);height:var(--mdc-icon-size,24px);flex-shrink:0'}
      });
      document.body.style.margin='14px';
      card.style.width=width+'px';card.style.height='720px';
      const owner=fixture.phones.find(phone=>phone.endpoint_id==='studio');
      host.push({kind:'delta',revision:1,phones:[{...owner,name:'Test',
        calls:[{...owner.calls[0],peer_name:peer}]}]});
      host.pushOwner({...ownerState,caller:peer,peer_name:peer,video_offered:true,sequence:2,revision:2});
    }""", {"width": width, "peer": peer})
    install_native_phone_contract(page)
    page.wait_for_function("card._els.answerVideo.hidden===false")
    page.wait_for_function("card._els.card.style.getPropertyValue('--dash-columns')!==''")


def incoming_geometry(page):
    return page.locator(".owner-call").evaluate("""panel=>{
      const box=node=>node.getBoundingClientRect().toJSON();
      const peer=panel.querySelector('.call-peer'),range=document.createRange();range.selectNodeContents(peer);
      const canvas=document.createElement('canvas'),context=canvas.getContext('2d');
      context.font=getComputedStyle(peer).font;
      return {panel:box(panel),copy:box(panel.querySelector('.call-copy')),peer:box(peer),
        text:peer.textContent,lines:[...range.getClientRects()].map(rect=>rect.toJSON()),
        normalNameWidth:context.measureText('Spotpear Ball v2').width,
        actions:box(panel.querySelector('.call-actions')),
        buttons:[...panel.querySelectorAll('.call-actions > button:not([hidden])')].map(button=>{
          const rect=box(button),text=button.querySelector('span'),range=document.createRange();range.selectNodeContents(text);
          const hit=button.getRootNode().elementFromPoint(rect.x+rect.width/2,rect.y+rect.height/2);
          return {...rect,label:button.innerText,reachable:hit===button||button.contains(hit),
            textFits:[...range.getClientRects()].every(r=>r.left>=rect.left&&r.right<=rect.right&&r.top>=rect.top&&r.bottom<=rect.bottom)};
        })};
    }""")


def assert_incoming_readable(geometry, peer):
    panel = geometry["panel"]
    assert geometry["text"] == peer
    assert geometry["copy"]["width"] >= geometry["normalNameWidth"], geometry
    if peer == "Spotpear Ball v2":
        assert len(geometry["lines"]) <= 2, geometry
    assert len(geometry["buttons"]) == 3
    for rect in [*geometry["lines"], *geometry["buttons"]]:
        assert rect["left"] >= panel["left"] and rect["right"] <= panel["right"], geometry
        assert rect["top"] >= panel["top"] and rect["bottom"] <= panel["bottom"], geometry
    for button in geometry["buttons"]:
        assert button["width"] >= 44 and button["height"] >= 44, geometry
        assert button["reachable"] and button["textFits"], geometry
        assert (button["left"] >= geometry["copy"]["right"]
                or button["top"] >= geometry["copy"]["bottom"]), geometry


@pytest.mark.parametrize("viewport,width,peer", [
    (1094, 1066, "Spotpear Ball v2"),
    (1480, 980, "Spotpear Ball v2"),
    (2200, 2172, "Spotpear Ball v2"),
    (1094, 1066, "Spotpear Ball v2 - Entrance intercom for the east reception and delivery waiting area"),
    (1480, 1094, "Spotpear Ball v2"),
], ids=["reported-desktop1094", "narrow-desktop-slot", "wide-desktop", "long-caller-name", "actual-card1094"])
def test_desktop_incoming_name_and_all_video_actions_fit(dashboard_page, tmp_path, viewport, width, peer):
    page = dashboard_page
    page.set_viewport_size({"width": viewport, "height": 900})
    incoming_video(page, width, peer)
    page.wait_for_function("!card.classList.contains('compact')")
    geometry = incoming_geometry(page)
    (tmp_path / "geometry.json").write_text(json.dumps(geometry, indent=2))
    page.screenshot(path=str(tmp_path / "incoming.png"))
    assert_incoming_readable(geometry, peer)
    if viewport == 2200:
        assert geometry["actions"]["top"] < geometry["copy"]["bottom"]


@pytest.mark.parametrize("dashboard_page", [
    {"width": 360, "height": 793}, {"width": 390, "height": 844}, {"width": 430, "height": 932},
], indirect=True, ids=["portrait360", "portrait390", "portrait430"])
def test_portrait_incoming_controls_and_name_keep_their_layout(dashboard_page, tmp_path):
    page = dashboard_page
    incoming_video(page, page.viewport_size["width"] - 28, "Spotpear Ball v2")
    page.wait_for_function("card.classList.contains('narrow')")
    geometry = incoming_geometry(page)
    (tmp_path / "geometry.json").write_text(json.dumps(geometry, indent=2))
    page.screenshot(path=str(tmp_path / "incoming.png"))
    assert_incoming_readable(geometry, "Spotpear Ball v2")
    assert geometry["actions"]["top"] >= geometry["copy"]["bottom"]
    page.locator(".owner-call .answer-video").click()
    assert page.evaluate("card._phoneView.answers.at(-1)") == {"video": True}
    page.locator(".owner-call .answer").click()
    assert page.evaluate("card._phoneView.answers.at(-1)") == {"video": False}
    page.locator(".owner-call .decline").click()
    assert page.evaluate("engine.actions.at(-1)") == ["decline", "studio-device", "mario-call"]
