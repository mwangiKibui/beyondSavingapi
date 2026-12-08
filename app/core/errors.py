from fastapi import HTTPException

GENERIC_ERROR_MESSAGE = "Something went wrong. Please try again."



class LegalConsentConflict(HTTPException):
    def __init__(self) -> None:
        super().__init__(409, "The Terms or Privacy Policy changed. Review the latest versions and try again.")
