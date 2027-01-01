## without_images
Compares two renders by their DOM boxes. Pass different PNG paths from render_page, taken before and after the change at the same viewport. Tolerance is in pixels, 0 means 2px. Identical image files and existing screen parses in .koda/renders/ can also be compared. A new image parse needs a VISION_MODEL that accepts images.

## needs_vision
This comparison needs a new image parse. The current model accepts only text. Compare two renders with DOM data or two saved parses, or tell the user that a model with image input needs to be set with VISION_MODEL.

## incomplete
The screenshot, DOM and metadata cannot be verified as one capture. Render the page again under a new name before comparing.

## changed
The image or capture changed during analysis. Check the current file and try again.
