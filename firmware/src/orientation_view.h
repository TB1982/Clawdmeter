#pragma once
#include <stdint.h>

// Which view the board's orientation asks for: the pure decision behind the
// turn-to-see-weather/stocks gesture in main.cpp, kept free of Arduino, LVGL
// and the HAL so it can be unit-tested on a host
// (firmware/test/test_orientation_view).
//
// main.cpp owns what happens on screen; this file only answers "given this
// quadrant, this home and whether a cable is in, which view, and did it
// change?".

enum TurnedView : uint8_t {
    TURNED_NONE = 0,     // at home, or upside down: no turned view
    TURNED_WEATHER,      // a quarter turn one way from home
    TURNED_STOCKS,       // a quarter turn the other way
};

// Home moves with the cable on a board whose USB port is on a side edge: it
// cannot stand in its battery stance with the cable in, so while VBUS is
// present usb_home is home. See BoardCaps::usb_home_quadrant.
inline uint8_t orientation_home(uint8_t home, bool has_usb_home,
                                uint8_t usb_home, bool vbus_in) {
    return (has_usb_home && vbus_in) ? usb_home : home;
}

// A quarter turn either way from home. Which physical direction is which
// depends on how the panel sits in its shell, so if they come out swapped in
// the hand it is these two lines that swap.
inline TurnedView orientation_view(uint8_t quadrant, uint8_t home) {
    if (quadrant == (uint8_t)((home + 1) % 4)) return TURNED_WEATHER;
    if (quadrant == (uint8_t)((home + 3) % 4)) return TURNED_STOCKS;
    return TURNED_NONE;
}

// Edge detector on the *view*, not the quadrant: plugging or unplugging the
// cable moves home without the board moving, and the screen has to follow
// that as well as a real turn. Returns true when the view changed; `was` gets
// the previous one so the caller can tell "left home" from "side to side".
struct OrientationTracker {
    TurnedView last = TURNED_NONE;   // the board boots treating itself as home

    bool update(TurnedView now, TurnedView* was) {
        if (now == last) return false;
        *was = last;
        last = now;
        return true;
    }
};
