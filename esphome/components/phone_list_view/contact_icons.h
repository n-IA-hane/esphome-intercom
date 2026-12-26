#pragma once

namespace esphome::phone_list_view {

// Shared by quick dial and directory rows. Only the quick dial renderer owns BLF.
template<typename Kind> constexpr const char *contact_icon(Kind kind) {
  switch (kind) {
    case Kind::ESP: return "\U000F061A";
    case Kind::SIP_ACCOUNT: return "\U000F01C3";
    case Kind::BROWSER: return "\U000F07D0";
    case Kind::CONTACT: return "\U000F011C";
    case Kind::AUTOMATION: return "\U000F06A9";
    case Kind::GROUP: return "\U000F0849";
    case Kind::MEDIA_PLAYER: return "\U000F04C3";
    case Kind::SERVICE: return "\U000F0493";
    default: return "\U000F0625";
  }
}

}  // namespace esphome::phone_list_view
