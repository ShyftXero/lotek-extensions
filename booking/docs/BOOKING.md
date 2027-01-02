# Booking: engagement capacity

Booking shows how many engagements each operator has in flight against his own capacity. Staff book spans of
whole days. There are no meeting times.

## Who can use it

- Every page needs a dashboard account that can write (operator, manager or admin). A viewer gets a 403.
- An admin sets the operators and their capacity under **Operators and capacity**.
- Any of these accounts can book for any operator, and sees every operator's load as numbers.
- The client, the days and the buttons of a booking are only for:
  - a manager or an admin
  - the account that entered the booking
  - the operator it is booked on, once an admin has linked his account
- Everybody else sees "1 not shown to you" instead, and a try to change the booking gets a 404.
- Booking has no roles of its own. lotek core owns roles.

### Link an operator to his account

1. The operator opens the bookings page. It shows his account ID while no operator is linked to him.
2. He gives the ID to an admin.
3. The admin enters it under **Operators and capacity**. The page then names the linked account. Check the name.

The link is the ID and not the username, because a username can be given to somebody else later.

## The calendar

- The calendar shows one month in whole weeks, Sunday first. **Earlier** and **Later** move by a month.
- A bar is a booking, from its first to its last day. A dashed bar is only requested. Select a bar to go to its
  entry, where the buttons are.
- You see bars only for the bookings you can handle. The numbers count all confirmed bookings.
- With all operators shown, a day names only the operators who have a load. Pick one operator to see his number
  on every day.
- Closed bookings (declined, cancelled, completed) are not in the calendar.

## How load is counted

- The load of a day is the number of **confirmed** bookings that cover it. The first and the last day count.
- Requested bookings do not count.

| Color | Meaning |
|---|---|
| green | below half of the capacity |
| yellow | half of the capacity or more |
| red | full or over |
| gray | the operator is not bookable |

The numbers are always next to the color, for example `1/2`.

Capacity warns and never blocks. A request that would overload the operator says so before you confirm it. A
booking that overloads him says so after you save it.

## Life of a booking

| Status | Can become |
|---|---|
| requested | confirmed, declined, cancelled |
| confirmed | completed, cancelled |
| declined, cancelled, completed | nothing, it is final |

To change the dates, cancel the booking and enter it again. A confirmed booking past its last day stays in the
list until somebody completes it. It adds no load to today.

## Settings

`timezone` (Settings, Extensions) is the one timezone that decides which day is today. The default is UTC.

## Not in this version

Client requests, "any available operator", a scheduler role, notifications, time off and holidays.
