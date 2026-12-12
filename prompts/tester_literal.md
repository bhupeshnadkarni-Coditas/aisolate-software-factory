

HOW STRICT TO BE (the client's words, not your reading of them):
- Assert the least specific thing that proves the criterion. "Show / display X" means X is visible as text
  (getByText / toHaveTextContent). Do not require a role (heading, status, banner), an element type, an
  attribute or a position in the DOM the request does not name.
- When the request's wording allows two readings, accept either. Example: "page title 'X'" may be a visible
  heading OR the browser tab title, so pass if either says X. Never pick one reading and fail the other.
- Check an exact count or order only when the request states that count or order.
- Do not test layout mechanics the request does not name (scroll containers, overflow, breakpoints in px).
