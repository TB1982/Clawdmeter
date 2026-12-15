// Host unit test for orientation_view.h — which view the board's orientation
// asks for, and when that changes. No Arduino/LVGL/hardware deps:
//
//   g++ -std=c++17 -I ../../src test_main.cpp -o t && ./t
//
// Quadrants below are the 2.16's: home 3 on battery, 0 with the cable in
// (its charging stance shows the weather screen without this — 2026-12-15).

#include "orientation_view.h"
#include <cstdio>

static int failures = 0;
#define CHECK(cond)                                                            \
    do {                                                                       \
        if (!(cond)) {                                                         \
            printf("FAIL %s:%d  %s\n", __FILE__, __LINE__, #cond);             \
            ++failures;                                                        \
        }                                                                      \
    } while (0)

static const uint8_t HOME = 3, USB_HOME = 0;

static uint8_t home_for(bool vbus) {
    return orientation_home(HOME, /*has_usb_home=*/true, USB_HOME, vbus);
}

static void home_follows_the_cable_only_on_boards_that_ask() {
    CHECK(home_for(false) == 3);
    CHECK(home_for(true) == 0);
    CHECK(orientation_home(HOME, /*has_usb_home=*/false, USB_HOME, true) == 3);
}

static void on_battery_the_quarter_turns_are_unchanged() {
    // The pre-existing mapping: weather at home+1, stocks at home+3.
    CHECK(orientation_view(3, home_for(false)) == TURNED_NONE);
    CHECK(orientation_view(0, home_for(false)) == TURNED_WEATHER);
    CHECK(orientation_view(2, home_for(false)) == TURNED_STOCKS);
    CHECK(orientation_view(1, home_for(false)) == TURNED_NONE);   // upside down
}

static void charging_stance_is_home_while_plugged_in() {
    // Quadrant 0 is how it stands on a desk with the cable in.
    CHECK(orientation_view(0, home_for(true)) == TURNED_NONE);
    // A quarter turn either way from there still reaches both views.
    CHECK(orientation_view(1, home_for(true)) == TURNED_WEATHER);
    CHECK(orientation_view(3, home_for(true)) == TURNED_STOCKS);
}

static void plugging_in_without_moving_leaves_the_turned_view() {
    OrientationTracker t;
    TurnedView was;
    // Standing in the charging stance on battery: weather.
    CHECK(t.update(orientation_view(0, home_for(false)), &was));
    CHECK(t.last == TURNED_WEATHER && was == TURNED_NONE);
    // Cable goes in, board doesn't move: back to home.
    CHECK(t.update(orientation_view(0, home_for(true)), &was));
    CHECK(t.last == TURNED_NONE && was == TURNED_WEATHER);
    // Cable comes out again: weather again.
    CHECK(t.update(orientation_view(0, home_for(false)), &was));
    CHECK(t.last == TURNED_WEATHER);
}

static void no_change_means_no_update() {
    OrientationTracker t;
    TurnedView was = TURNED_STOCKS;
    CHECK(!t.update(TURNED_NONE, &was));     // boots at home
    CHECK(was == TURNED_STOCKS);             // untouched when nothing changed
    CHECK(t.update(TURNED_STOCKS, &was));
    CHECK(!t.update(TURNED_STOCKS, &was));
}

static void side_to_side_reports_where_it_came_from() {
    OrientationTracker t;
    TurnedView was;
    t.update(TURNED_WEATHER, &was);
    CHECK(t.update(TURNED_STOCKS, &was));
    CHECK(was == TURNED_WEATHER);            // caller must not save a "before" view
}

int main() {
    home_follows_the_cable_only_on_boards_that_ask();
    on_battery_the_quarter_turns_are_unchanged();
    charging_stance_is_home_while_plugged_in();
    plugging_in_without_moving_leaves_the_turned_view();
    no_change_means_no_update();
    side_to_side_reports_where_it_came_from();
    if (failures) { printf("%d failure(s)\n", failures); return 1; }
    printf("all orientation_view tests passed\n");
    return 0;
}
