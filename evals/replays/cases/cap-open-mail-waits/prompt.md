`check_messages` with `wait_seconds` sleeps in one of the server's worker threads, and every other tool call and dashboard page needs those threads too. A few people with many apps connected can hold them all and stall the site for everyone.

Cap it: in `Mailbox.check_messages`, at most 8 waits may be open at once in one server process. A call past that doesn't wait. It answers at once, with `waited` false and a `wait_skipped` that says the server has too many waits open.
