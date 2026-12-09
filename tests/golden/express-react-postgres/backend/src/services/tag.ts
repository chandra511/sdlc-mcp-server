// Tag business rules. Created once by SDLC Forge; this file is yours (it is never overwritten).
// Override the hooks of CrudService (validateCreate, validateUpdate, afterCreate, beforeDelete) or
// ownership() to change who may see the records.
import { TagMeta } from "../models/tag.js";
import { CrudService, type CurrentUser } from "./base.js";

export class TagService extends CrudService {
  constructor(user: CurrentUser | null = null) {
    super(TagMeta, user);
  }
}
