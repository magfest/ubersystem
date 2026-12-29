// Shared helpers for EventCalendar (uber/static/event-calendar-*) views.

// True when the event starts and ends on different calendar days.
var isSplitAcrossDays = function (event) {
    if (!event.end) {
        return false;
    }
    // Subtract 1ms so an event ending exactly at midnight isn't treated as split
    let lastMoment = new Date(event.end.getTime() - 1);
    return event.start.toDateString() !== lastMoment.toDateString();
};

// True when a time grid view (timeGridWeek, timeGridDay, resourceTimeGridDay) will split
// this event into multiple per-day chunks. EventCalendar's eventContent callback doesn't say
// which chunk it is rendering, so every chunk of a split event gets the same answer.
var isSplitOnTimeGrid = function (event, view) {
    return view.type.includes('timeGrid') && isSplitAcrossDays(event);
};
