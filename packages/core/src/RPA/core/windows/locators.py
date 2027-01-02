import functools
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple, Union

from RPA.core.locators import LocatorsDatabase, WindowsLocator
from RPA.core.vendor.deco import keyword as method
from RPA.core.windows.context import (
    COMError,
    ElementNotFound,
    WindowControlError,
    WindowsContext,
    with_timeout,
)
from RPA.core.windows.helpers import IS_WINDOWS

# Define placeholder objects
auto = None
Control = None

if IS_WINDOWS:
    import uiautomation as auto  # pylint: disable=import-error
    from uiautomation.uiautomation import Control  # pylint: disable=import-error


Locator = Union["WindowsElement", str]
SearchType = Dict[str, Union[str, int, List[int]]]


@dataclass
class WindowsElement:
    """Represent Control as dataclass"""

    item: "Control"
    locator: Optional[Locator] = None
    name: str = ""
    automation_id: str = ""
    control_type: str = ""
    class_name: str = ""
    left: int = -1
    right: int = -1
    top: int = -1
    bottom: int = -1
    width: int = -1
    height: int = -1
    xcenter: int = -1
    ycenter: int = -1

    def __init__(self, item: "Control", locator: Optional[Locator]):
        self.item: "Control" = item
        self.locator: Optional[Locator] = locator
        self.name = item.Name
        self.automation_id = item.AutomationId
        self.control_type = item.ControlTypeName
        self.class_name = item.ClassName
        # If there's no rectangle, then all coords are defaulting to -1.
        rect = item.BoundingRectangle
        if rect:
            self.left = rect.left
            self.right = rect.right
            self.top = rect.top
            self.bottom = rect.bottom
            self.width = rect.width()
            self.height = rect.height()
            self.xcenter = rect.xcenter()
            self.ycenter = rect.ycenter()

        self._sibling_element_compare = {
            # <locator_strategy>: <element_attribute>
            "id": "automation_id",
            "automationid": "automation_id",
            re.compile(r"(?<!sub)name:"): "name",
            "subname": self._cmp_subname,
            "regex": self._cmp_regex,
            "class": "class_name",
            "control": "control_type",
            "type": "control_type",
        }

    def __repr__(self) -> str:
        """Safe string representation that avoids accessing underlying control.

        This prevents deadlocks when logging tries to format WindowsElement objects,
        as it uses only cached properties and doesn't access the uiautomation control
        which might trigger additional logging operations.
        """
        parts = []
        if self.name:
            parts.append(f"name={self.name!r}")
        if self.automation_id:
            parts.append(f"id={self.automation_id!r}")
        if self.control_type:
            parts.append(f"type={self.control_type!r}")
        if self.class_name:
            parts.append(f"class={self.class_name!r}")
        if self.locator:
            parts.append(f"locator={self.locator!r}")
        if parts:
            return f"WindowsElement({', '.join(parts)})"
        return "WindowsElement()"

    @staticmethod
    def _get_locator_value(locator: str, strategy: str) -> str:
        # pylint: disable=not-an-iterable
        for loc in MatchObject.parse_locator(locator).locators:
            if loc[0] == strategy:
                return loc[1]

        raise ValueError(
            f"couldn't find {strategy!r} in parsed final sub-locator: {locator}"
        )

    @classmethod
    def _cmp_subname(cls, win_elem: "WindowsElement", *, locator: str) -> bool:
        subname = cls._get_locator_value(locator, "SubName")
        return subname in win_elem.name

    @classmethod
    def _cmp_regex(cls, win_elem: "WindowsElement", *, locator: str) -> bool:
        pattern = cls._get_locator_value(locator, "RegexName")
        return bool(re.match(pattern, win_elem.name))

    @staticmethod
    def norm_locator(locator: Optional[Locator]) -> Optional[str]:
        while locator:
            if isinstance(locator, WindowsElement):
                locator = locator.locator
            else:  # finally, reached a string locator
                break
        return locator

    def is_sibling(self, win_elem: "WindowsElement") -> bool:
        """Returns `True` if the provided window element is a sibling."""
        locator: Optional[str] = self.norm_locator(win_elem)
        if not locator:
            return True  # nothing to check here, can be considered sibling

        last_locator_part = locator.split(MatchObject.TREE_SEP)[-1]
        cmp_attrs = []
        for strategy, attr_or_func in self._sibling_element_compare.items():
            if isinstance(strategy, str):
                strategy_regex = re.compile(rf"{strategy}:")
            else:
                strategy_regex = strategy
            if strategy_regex.search(last_locator_part):
                cmp_attrs.append(attr_or_func)
        # Name comparison is assumed by default if no strategies are found at all.
        cmp_attrs = cmp_attrs or ["name"]
        for attr_or_func in cmp_attrs:
            if isinstance(attr_or_func, str):
                status = getattr(self, attr_or_func) == getattr(win_elem, attr_or_func)
            else:
                status = attr_or_func(  # pylint: disable=not-callable
                    win_elem, locator=last_locator_part
                )
            if not status:
                return False

        return True


@dataclass
class MatchObject:
    """Represents all locator parts as object properties"""

    _WINDOWS_LOCATOR_STRATEGIES = {
        # RPA-strategy: UIA-strategy
        "automationid": "AutomationId",
        "id": "AutomationId",
        "class": "ClassName",
        "control": "ControlType",
        "depth": "searchDepth",
        "name": "Name",
        "regex": "RegexName",
        "subname": "SubName",
        "type": "ControlType",
        "index": "foundIndex",
        "offset": "offset",
        "desktop": "desktop",
        "process": "process",
        "handle": "handle",
        "executable": "executable",
        "path": "path",
    }
    TREE_SEP = " > "
    PATH_SEP = "|"  # path locator index separator
    QUOTE = '"'  # enclosing quote character (double-quote; single-quote also accepted)
    _LOCATOR_REGEX = re.compile(r"""\S*"[^"]+"|\S*'[^']+'|\S+""", re.IGNORECASE)
    # Matches a stray `locator=` keyword-argument prefix (optionally followed by an
    # unmatched quote character) that can end up glued onto the strategy token, e.g.
    # when a value like `locator='executable:...` gets swallowed whole by
    # `_LOCATOR_REGEX` due to its unclosed quote.
    _STRAY_LOCATOR_PREFIX_REGEX = re.compile(r"^locator=['\"]?", re.IGNORECASE)
    _LOGGER = logging.getLogger(__name__)

    locators: List[Tuple] = field(default_factory=list)
    _classes: Set[str] = field(default_factory=set)
    max_level: int = 0

    @classmethod
    def parse_locator(cls, locator: str) -> "MatchObject":
        match_object = MatchObject()
        locator_tree = [loc.strip() for loc in locator.split(cls.TREE_SEP)]
        for level, branch in enumerate(locator_tree):
            default_values = []
            for part in cls._LOCATOR_REGEX.finditer(branch):
                match_object.handle_locator_part(
                    level, part.group().strip(), default_values
                )
            if default_values:
                match_object.add_locator("Name", " ".join(default_values), level=level)
        if not match_object.locators:
            match_object.add_locator("Name", locator)
        return match_object

    def handle_locator_part(
        self, level: int, part_text: str, default_values: List[str]
    ) -> None:
        if not part_text:
            return

        add_locator = functools.partial(self.add_locator, level=level)

        if part_text in ("and", "or", "desktop"):
            # NOTE(cmin764): Only "and" is supported at the moment. (match type is
            #  ignored and spaces are treated as "and"s by default)
            if part_text == "desktop":
                add_locator("desktop", "desktop")
            return

        try:
            strategy, value = part_text.split(":", 1)
        except ValueError:
            self._LOGGER.debug("No locator strategy found. (assuming 'name')")
            default_values.append(part_text)
            return

        stray_match = self._STRAY_LOCATOR_PREFIX_REGEX.match(strategy)
        clean_strategy = strategy[stray_match.end() :] if stray_match else strategy

        control_strategy = self._WINDOWS_LOCATOR_STRATEGIES.get(clean_strategy)
        if control_strategy:
            if stray_match:
                self._LOGGER.warning(
                    "Locator part %r looked malformed (stray %r prefix); using"
                    " strategy %r instead.",
                    part_text,
                    stray_match.group(),
                    clean_strategy,
                )
            if default_values:
                add_locator("Name", " ".join(default_values))
                default_values.clear()
            add_locator(control_strategy, value)
        else:
            self._LOGGER.warning(
                "Invalid locator strategy %r! (assuming 'name')", strategy
            )
            default_values.append(part_text)

    def add_locator(self, control_strategy: str, value: str, level: int = 0) -> None:
        # Spaces inside a quoted class name are part of the UIA ClassName.
        if (
            control_strategy == "ClassName"
            and value.startswith(('"', "'"))
            and value.endswith(value[0])
        ):
            value = value[1:-1]
        else:
            value = value.strip("\"' ")
        if not value:
            return

        self.max_level = max(self.max_level, level)

        if control_strategy in ("foundIndex", "searchDepth", "handle"):
            value = int(value)
        elif control_strategy == "ControlType":
            value = value if value.endswith("Control") else f"{value}Control"
        elif control_strategy == "ClassName":
            self._classes.add(value.lower())  # pylint: disable=no-member
        elif control_strategy == "path":
            value = [
                int(idx)
                for idx in value.strip(f" {self.PATH_SEP}").split(self.PATH_SEP)
            ]
        self.locators.append(  # pylint: disable=no-member
            (control_strategy, value, level)
        )

    @property
    def classes(self) -> List[str]:
        return list(self._classes)


class LocatorMethods(WindowsContext):
    """Keywords for finding Windows GUI elements"""

    # COM error code for RPC_E_CANTCALLOUT_ININPUTSYNCCALL
    # This occurs when COM calls are made during synchronous input operations
    _COM_ERROR_CANTCALLOUT = 0x8001010D

    def __init__(self, ctx, locators_path: Optional[str] = None):
        super().__init__(ctx)
        self._locators_path = locators_path

    @staticmethod
    def _is_com_cantcallout_error(err: Exception) -> bool:
        """Check if the error is the specific COM error 0x8001010d.

        Args:
            err: The exception to check
        Returns:
            True if the error is the COM cantcallout error
        """
        if not isinstance(err, COMError):
            return False
        # Check hresult attribute if available
        if hasattr(err, "hresult"):
            return err.hresult == LocatorMethods._COM_ERROR_CANTCALLOUT
        # Check args for error code
        if err.args and len(err.args) > 0:
            # Sometimes the error code is in the first argument
            error_code = err.args[0]
            if isinstance(error_code, int):
                return error_code == LocatorMethods._COM_ERROR_CANTCALLOUT
        return False

    @staticmethod
    def _get_desktop_control() -> "Control":
        """Get desktop control with retry logic for COM errors.

        Returns:
            Desktop control object
        Raises:
            COMError: If control cannot be created after retries
        """
        max_retries = 3
        retry_delay = 0.1

        for attempt in range(max_retries):
            try:
                root_control = auto.GetRootControl()
                new_control = Control.CreateControlFromControl(root_control)
                new_control.robocorp_click_offset = None
                return new_control
            except COMError as err:
                if LocatorMethods._is_com_cantcallout_error(err) and attempt < max_retries - 1:
                    logging.getLogger(__name__).debug(
                        "COM error 0x8001010d during desktop control creation (attempt %d/%d), retrying...",
                        attempt + 1,
                        max_retries,
                    )
                    time.sleep(retry_delay)
                    continue
                raise

    @classmethod
    def get_desktop_element(cls, locator: Optional[Locator] = None) -> WindowsElement:
        desktop_control = cls._get_desktop_control()
        return WindowsElement(desktop_control, locator)

    @staticmethod
    def _get_control_from_params(
        search_params: SearchType, root_control: Optional["Control"] = None
    ) -> "Control":
        """Get control from search parameters with retry logic for COM errors.

        Args:
            search_params: Search parameters dictionary
            root_control: Optional root control to search from
        Returns:
            Control object matching the search parameters
        Raises:
            LookupError: If control cannot be found after retries
        """
        search_params = search_params.copy()  # to keep idempotent behaviour
        offset = search_params.pop("offset", None)
        control_type = search_params.pop("ControlType", "Control")
        ElementControl = getattr(root_control, control_type, Control)

        # Retry logic for COM errors, especially 0x8001010d
        max_retries = 3
        retry_delay = 0.1  # 100ms delay between retries

        for attempt in range(max_retries):
            try:
                control = ElementControl(**search_params)
                new_control = Control.CreateControlFromControl(control)
                new_control.robocorp_click_offset = offset
                return new_control
            except COMError as err:
                if LocatorMethods._is_com_cantcallout_error(err) and attempt < max_retries - 1:
                    # Log and retry for COM cantcallout errors
                    logging.getLogger(__name__).debug(
                        "COM error 0x8001010d during control creation (attempt %d/%d), retrying...",
                        attempt + 1,
                        max_retries,
                    )
                    time.sleep(retry_delay)
                    continue
                # Re-raise if not retryable or out of retries
                raise

    def _get_control_from_listed_windows(
        self, search_params: SearchType, *, param_type: str, win_type: str
    ) -> "Control":
        search_params = search_params.copy()  # to keep idempotent behaviour
        win_value = search_params.pop(param_type)
        window_list = self.ctx.list_windows()
        if param_type == "executable":
            # Windows file names are case-insensitive, so `executable:notepad.exe`
            # has to match a process listed as `Notepad.exe`. Only the executable
            # is compared this way; `handle` is numeric and matched as-is.
            win_value_folded = str(win_value).casefold()
            matches = [
                win
                for win in window_list
                if str(win[win_type]).casefold() == win_value_folded
            ]
        else:
            matches = [win for win in window_list if win[win_type] == win_value]
        if not matches:
            raise WindowControlError(
                f"Could not locate window with {param_type} {win_value!r}"
            )
        elif len(matches) > 1:
            raise WindowControlError(
                f"Found more than one window with {param_type} {win_value!r}"
            )
        self.logger.info("Found process with window title: %r", matches[0]["title"])
        search_params["Name"] = matches[0]["title"]
        return self._get_control_from_params(search_params)

    def _get_control_from_path(
        self, search_params: SearchType, root_control: "Control"
    ) -> "Control":
        """Follow a path in the tree of controls until reaching the final target.

        Args:
            search_params: Search parameters containing the path
            root_control: Root control to start from
        Returns:
            Control at the end of the path
        Raises:
            ElementNotFound: If path cannot be followed within the active timeout
        """
        # Follow a path in the tree of controls until reaching the final target.
        search_params = search_params.copy()  # to keep idempotent behaviour
        path = search_params["path"]
        current = root_control
        to_path = lambda idx: (  # noqa: E731, pylint: disable=unnecessary-lambda-assignment
            MatchObject.PATH_SEP.join(str(pos) for pos in path[:idx])
        )

        max_retries = 3
        retry_delay = 0.1
        # Respect the active timeout (set via @with_timeout / SetGlobalSearchTimeout).
        # self.current_timeout reads auto.uiautomation.TIME_OUT_SECOND which is kept
        # in sync by the set_timeout() context manager.
        timeout = self.current_timeout if IS_WINDOWS else 0.0
        deadline = time.monotonic() + timeout

        for index, position in enumerate(path):
            # Retry at this path step until the child appears or the timeout expires.
            while True:
                # Inner retry loop for transient COM errors on GetChildren().
                last_error = None
                children = None
                for attempt in range(max_retries):
                    try:
                        children = current.GetChildren()
                        break
                    except COMError as err:
                        last_error = err
                        if (
                            LocatorMethods._is_com_cantcallout_error(err)
                            and attempt < max_retries - 1
                        ):
                            self.logger.debug(
                                "COM error 0x8001010d during GetChildren"
                                " (attempt %d/%d), retrying...",
                                attempt + 1,
                                max_retries,
                            )
                            time.sleep(retry_delay)
                            continue
                        # Non-retryable error or last attempt, raise immediately
                        raise
                if children is None and last_error is not None:
                    raise last_error

                if position <= len(children):
                    break  # Child is available — proceed

                # Child not present yet; wait if the timeout allows it.
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ElementNotFound(
                        f"Unable to retrieve child on position {position!r} under a"
                        f" parent with partial path {to_path(index)!r}"
                    )
                self.logger.debug(
                    "Child at position %d not yet available (%d children found),"
                    " retrying for %.2fs...",
                    position,
                    len(children),
                    remaining,
                )
                time.sleep(min(retry_delay, remaining))

            current = children[position - 1]
            # Log position only to avoid deadlock from control.__repr__
            self.logger.debug("On child position %d found control", position)

        offset = search_params.get("offset")
        current.robocorp_click_offset = offset
        return current

    def _get_control_with_locator_part(
        self, locator: str, search_depth: int, root_control: "Control"
    ) -> "Control":
        # Prepare control search parameters.
        match_object = MatchObject.parse_locator(locator)
        self.logger.info("Locator %r produced matcher: %s", locator, match_object)
        search_params = {}
        for loc in match_object.locators:  # pylint: disable=not-an-iterable
            search_params[loc[0]] = loc[1]
        if "searchDepth" not in search_params:
            search_params["searchDepth"] = search_depth
        elif {"desktop", "path"} & set(search_params):
            self.logger.warning(
                "Depth strategy has no effect on 'desktop:' or 'path:' ones!"
            )

        # Obtain an element with the search parameters.
        if "desktop" in search_params:
            return self._get_desktop_control()

        if "executable" in search_params:
            return self._get_control_from_listed_windows(
                search_params, param_type="executable", win_type="name"
            )

        if "handle" in search_params:
            return self._get_control_from_listed_windows(
                search_params, param_type="handle", win_type="handle"
            )

        if "path" in search_params:
            return self._get_control_from_path(search_params, root_control)

        return self._get_control_from_params(search_params, root_control=root_control)

    def _load_by_alias(self, criteria: str) -> str:
        try:
            locator = LocatorsDatabase.load_by_name(criteria, self._locators_path)
            if isinstance(locator, WindowsLocator):
                return locator.value
        except ValueError:
            pass

        return criteria

    def _resolve_root(self, root_element: Optional[WindowsElement]) -> WindowsElement:
        # Explicit root element > set anchor > active window > Desktop.
        root = (
            self._window_or_none(root_element)
            or self.anchor
            or self.window
            or self.get_desktop_element()
        )
        self.logger.info("Resulted root element: %s", root)
        return root

    def _get_element_by_locator_string(
        self, locator: str, search_depth: int, root_element: Optional[WindowsElement]
    ) -> WindowsElement:
        """Get element by locator string with COM error handling.

        Args:
            locator: Locator string to search for
            search_depth: Maximum search depth
            root_element: Optional root element to start from
        Returns:
            WindowsElement matching the locator
        Raises:
            ElementNotFound: If element cannot be found
        """
        root_control = self._resolve_root(root_element).item
        locator_parts = locator.split(MatchObject.TREE_SEP)
        assert locator_parts, "empty locator"

        try:
            for locator_part in locator_parts:
                # Log locator part instead of control to avoid deadlock from control.__repr__
                self.logger.debug("Searching for locator part: %r", locator_part)
                control = self._get_control_with_locator_part(
                    locator_part, search_depth, root_control
                )
                root_control = control
        except LookupError as err:
            raise ElementNotFound(
                f"Element not found with locator {locator!r}"
            ) from err
        except COMError as err:
            # Handle COM errors that might occur during element finding
            if LocatorMethods._is_com_cantcallout_error(err):
                self.logger.warning(
                    "COM error 0x8001010d during element search with locator %r. "
                    "This may occur during synchronous input operations. "
                    "Consider adding a small delay before this operation.",
                    locator,
                )
            raise ElementNotFound(
                f"Element not found with locator {locator!r} due to COM error: {err}"
            ) from err

        # If we get here, a `control` item was found.
        return WindowsElement(control, locator)

    @method
    @with_timeout
    def get_element(
        self,
        locator: Optional[Locator] = None,
        search_depth: int = 8,
        root_element: Optional[WindowsElement] = None,
        timeout: Optional[float] = None,  # pylint: disable=unused-argument
    ) -> WindowsElement:
        if isinstance(locator, str):
            locator = self._load_by_alias(locator)
        self.logger.info("Getting element with locator: %s", locator)
        if not locator:
            return self._resolve_root(root_element)
        elif isinstance(locator, str):
            element = self._get_element_by_locator_string(
                locator, search_depth, root_element
            )
        else:
            element = locator
        if self._window_or_none(element) is None:
            raise ElementNotFound(f"Unable to get element with {locator!r}")
        self.logger.info("Returning element: %s", element)
        return element
