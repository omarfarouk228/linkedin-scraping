from pydantic import BaseModel
from typing import Optional, List


class Experience(BaseModel):
    title: str
    company: str
    duration: Optional[str] = None
    location: Optional[str] = None
    description: Optional[str] = None


class Education(BaseModel):
    school: str
    degree: Optional[str] = None
    field: Optional[str] = None
    duration: Optional[str] = None


class Certification(BaseModel):
    name: str
    organization: Optional[str] = None
    issued_date: Optional[str] = None


class LinkedInProfile(BaseModel):
    full_name: str
    headline: Optional[str] = None
    location: Optional[str] = None
    about: Optional[str] = None
    experiences: List[Experience] = []
    education: List[Education] = []
    certifications: List[Certification] = []
    profile_url: str
    scraped_at: str
    cached: bool = False
